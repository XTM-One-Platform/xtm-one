# SPDX-License-Identifier: Apache-2.0

"""The model catalog: LiteLLM's model map, read from a GitHub file, held in memory.

What it answers
---------------
Per model key (``gpt-5``, ``anthropic/claude-sonnet-4-5``, ``bedrock/...``),
what the platform reads at runtime (:data:`CATALOG_FIELDS`):

* ``mode`` - chat, embedding, image_generation, audio_speech, ... - read by
  ``app.llm.router`` (``is_chat_capable_model``, ``is_image_model``,
  ``is_embedding_model``, ``is_video_model``, ``is_speech_model``);
* ``max_input_tokens`` / ``max_output_tokens`` / ``max_tokens`` - read by
  ``app.llm.model_limits`` (tier 2 of the context-window and max-output chains).

The prices of the same file go to ``llm_model_prices``
(``services.tracing.price_loader``), not here.

Where it comes from
-------------------
The platform ships no copy of the file. An administrator names a GitHub file in
Settings > Usage and quotas > Model pricing (``model_catalog.source_url``;
NULL: ``MODEL_PRICES_GIT_SYNC_URL``, else :data:`DEFAULT_SOURCE_URL`), as GitHub
shows it (``https://github.com/<owner>/<repo>/blob/<ref>/<path>``) or as its raw
URL. :func:`pull_model_catalog` reads it on "Sync now" and, once somebody named a
source (:func:`source_configured`, #7563: nothing is downloaded before), on the
scheduler's first tick and every ``MODEL_PRICES_GIT_SYNC_INTERVAL_MINUTES`` after -
and keeps the projection in the ``model_catalog`` row. Only GitHub hosts are read: the URL
is an administrator's, fetched by the server.

Per-process snapshot
--------------------
Every web and worker process holds the projection in memory (:func:`entries`,
read synchronously on the request path) and reloads it when the stored
``content_sha256`` changes (:func:`refresh_model_catalog`, at startup and in the
security options refresh loop). Readers that derive sets from it cache them
by :func:`generation`. A process that has read no catalog yet (first boot, no
network) answers with an empty map: the router then fails open and the limit
chains fall to their family tables.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, unquote, urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.egress import egress_client

# The row's model is imported where it is used: the router and the model limits
# import this module from everywhere, and a top-level import of a model from
# there deadlocks concurrent first imports (test_openapi_import_concurrent_import).
if TYPE_CHECKING:
    from app.models.model_catalog import ModelCatalog

logger = logging.getLogger(__name__)

#: The LiteLLM file read when neither the administrator nor the deployment names one.
DEFAULT_SOURCE_URL = "https://github.com/BerriAI/litellm/blob/main/model_prices_and_context_window.json"

#: The fields of a catalog entry the platform reads at runtime.
CATALOG_FIELDS: tuple[str, ...] = ("mode", "max_input_tokens", "max_output_tokens", "max_tokens")

#: The most the file may weigh (LiteLLM's is ~5 MB).
MAX_FILE_BYTES = 32 * 1024 * 1024

#: The longest URL the setting stores (``model_catalog.source_url``).
MAX_URL_LENGTH = 2048

_GITHUB_WEB_HOSTS = frozenset({"github.com", "www.github.com"})
_GITHUB_RAW_HOST = "raw.githubusercontent.com"
#: Kept in ``last_error``: enough to say what failed, never a whole response.
_MAX_ERROR_LENGTH = 500

_EMPTY: Mapping[str, Mapping[str, Any]] = MappingProxyType({})


class ModelCatalogSourceError(Exception):
    """The source cannot be read: a bad URL, GitHub, the file."""


@dataclass(slots=True)
class _Snapshot:
    entries: Mapping[str, Mapping[str, Any]]
    sha256: str | None
    generation: int


_snapshot = _Snapshot(entries=_EMPTY, sha256=None, generation=0)


def entries() -> Mapping[str, Mapping[str, Any]]:
    """This process's catalog: ``{model key: {field: value}}``, empty until one is read."""
    return _snapshot.entries


def generation() -> int:
    """Bumped each time this process installs another catalog: the cache key of derived sets."""
    return _snapshot.generation


def current_sha256() -> str | None:
    """The SHA-256 of the file this process's catalog was read from."""
    return _snapshot.sha256


def install(projected: Mapping[str, Mapping[str, Any]], sha256: str | None) -> None:
    """Make *projected* this process's catalog (a no-op when it is the one installed)."""
    global _snapshot
    if sha256 is not None and sha256 == _snapshot.sha256:
        return
    frozen = MappingProxyType({key: MappingProxyType(dict(value)) for key, value in projected.items()})
    _snapshot = _Snapshot(entries=frozen, sha256=sha256, generation=_snapshot.generation + 1)


def project(raw: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """The runtime fields (:data:`CATALOG_FIELDS`) of each model entry of a LiteLLM map."""
    out: dict[str, dict[str, Any]] = {}
    for key, value in raw.items():
        if key == "sample_spec" or not isinstance(key, str) or not isinstance(value, dict):
            continue
        out[key] = {field: value[field] for field in CATALOG_FIELDS if value.get(field) is not None}
    return out


def looks_like_litellm_map(raw: Any) -> bool:
    """Whether *raw* is LiteLLM's model map: an object whose entries carry a mode or a provider."""
    if not isinstance(raw, dict):
        return False
    seen = 0
    for key, value in raw.items():
        if key == "sample_spec" or not isinstance(value, dict):
            continue
        if "mode" in value or "litellm_provider" in value:
            return True
        seen += 1
        if seen >= 20:
            break
    return False


def default_source_url() -> str:
    """The file read when the administrator names none: the deployment's, else LiteLLM's."""
    return (settings.model_prices_git_sync_url or "").strip() or DEFAULT_SOURCE_URL


async def source_configured() -> bool:
    """Whether somebody chose to have the catalog read: an administrator who named a file or synced the
    default one, or the deployment (``MODEL_PRICES_GIT_SYNC_URL`` or ``MODEL_PRICES_GIT_SYNC_ENABLED``)."""
    from app.core.database import async_session

    if settings.model_prices_git_sync_enabled or (settings.model_prices_git_sync_url or "").strip():
        return True
    async with async_session() as db:
        row = await load_row(db)
    return bool(row is not None and row.source_url)


def raw_file_url(url: str) -> str:
    """The raw URL of a GitHub file, given as GitHub shows it or as its raw URL.

    ``https://github.com/<owner>/<repo>/blob/<ref>/<path>`` (``raw`` in place of
    ``blob`` too) or ``https://raw.githubusercontent.com/<owner>/<repo>/<ref>/<path>``.
    Anything else - another host, a folder, a query - is refused: the server
    fetches what an administrator typed. A ref holding a ``/`` cannot be told
    from the path in GitHub's links and is read as its first segment.
    """
    text = (url or "").strip()
    if len(text) > MAX_URL_LENGTH:
        raise ModelCatalogSourceError(f"The URL is longer than {MAX_URL_LENGTH} characters.")
    try:
        parsed = urlparse(text)
    except ValueError as exc:
        raise ModelCatalogSourceError("The URL cannot be read.") from exc
    host = (parsed.hostname or "").lower()
    segments = [unquote(segment) for segment in parsed.path.split("/") if segment]
    malformed = (
        parsed.scheme != "https"
        or parsed.port is not None
        or parsed.username
        or parsed.query
        or parsed.fragment
        or any(segment in (".", "..") or "\\" in segment for segment in segments)
    )
    if not malformed and host in _GITHUB_WEB_HOSTS and len(segments) >= 5 and segments[2] in ("blob", "raw"):
        owner, repo, ref, path = segments[0], segments[1], segments[3], segments[4:]
    elif not malformed and host == _GITHUB_RAW_HOST and len(segments) >= 4:
        owner, repo, ref, path = segments[0], segments[1], segments[2], segments[3:]
    else:
        raise ModelCatalogSourceError(
            "Use a GitHub file URL: https://github.com/OWNER/REPO/blob/BRANCH/PATH.json, "
            "or its raw.githubusercontent.com URL."
        )
    if not path[-1].lower().endswith(".json"):
        raise ModelCatalogSourceError("The URL must name a .json file.")
    quoted = "/".join(quote(part, safe="") for part in (owner, repo, ref, *path))
    return f"https://{_GITHUB_RAW_HOST}/{quoted}"


async def fetch_source(raw_url: str) -> tuple[dict[str, Any], str]:
    """Read the file at *raw_url*: ``(the parsed LiteLLM map, SHA-256 of its bytes)``."""
    timeout = httpx.Timeout(float(settings.model_prices_git_sync_timeout_secs), connect=10.0)
    body = bytearray()
    try:
        async with (
            egress_client(timeout=timeout, follow_redirects=False) as client,
            client.stream("GET", raw_url, headers={"Accept": "application/json"}) as resp,
        ):
            if resp.status_code == 404:
                raise ModelCatalogSourceError(f"GitHub has no file at {raw_url} (404).")
            if resp.status_code != 200:
                # A redirect included: the URL read is the one checked, nowhere else.
                raise ModelCatalogSourceError(f"GitHub answered {resp.status_code} for {raw_url}.")
            async for chunk in resp.aiter_bytes():
                body.extend(chunk)
                if len(body) > MAX_FILE_BYTES:
                    raise ModelCatalogSourceError(
                        f"The file is over {MAX_FILE_BYTES // (1024 * 1024)} MB: not a model catalog."
                    )
    except httpx.HTTPError as exc:
        raise ModelCatalogSourceError(f"GitHub could not be reached: {type(exc).__name__}.") from exc
    try:
        raw = json.loads(bytes(body).decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ModelCatalogSourceError("The file is not valid JSON.") from exc
    if not looks_like_litellm_map(raw):
        raise ModelCatalogSourceError("The file is not a LiteLLM model map (model_prices_and_context_window.json).")
    return raw, hashlib.sha256(bytes(body)).hexdigest()


async def load_row(db: AsyncSession) -> ModelCatalog | None:
    """The catalog row, ``None`` before the first read or setting."""
    from app.models.model_catalog import ModelCatalog

    return (await db.execute(select(ModelCatalog).limit(1))).scalar_one_or_none()


async def _row_for_update(db: AsyncSession) -> ModelCatalog:
    """The catalog row, locked; created first when there is none (two processes racing create one)."""
    from app.models.model_catalog import ModelCatalog

    await db.execute(
        pg_insert(ModelCatalog)
        .values(id=uuid.uuid4(), model_count=0, updated_at=datetime.now(UTC))
        .on_conflict_do_nothing()
    )
    return (await db.execute(select(ModelCatalog).limit(1).with_for_update())).scalar_one()


async def read_source_url() -> str:
    """The file the catalog is read from: the administrator's, else the default."""
    from app.core.database import async_session

    async with async_session() as db:
        row = await load_row(db)
    return (row.source_url if row is not None and row.source_url else None) or default_source_url()


@dataclass(frozen=True, slots=True)
class CatalogPull:
    """One read of the source: the file as parsed, and what changed."""

    raw: dict[str, Any]
    sha256: str
    fetched_from: str
    model_count: int
    #: Whether the stored catalog changed (another file, or a first read).
    changed: bool


async def pull_model_catalog(url: str | None = None, *, chosen: bool = False) -> CatalogPull:
    """Read the source, store its projection and install it in this process.

    *url* given (an administrator's "Sync now" with a new URL): it becomes the
    stored source once read, never before - a URL that cannot be read is not
    saved. Without one, the stored source is read and a failure is recorded in
    ``last_error``. The download runs outside any database session; each write
    is its own short transaction.

    *chosen*: an administrator asked for this read. With no source stored nor set
    by the deployment, LiteLLM's file is then stored as the source, so the
    schedule reads it again. ``fetched_from`` cannot say it: the reads made before
    #7563, which nobody asked for, filled it too.
    """
    from app.core.database import async_session

    source = url.strip() if url and url.strip() else await read_source_url()
    try:
        raw_url = raw_file_url(source)
        raw, sha256 = await fetch_source(raw_url)
    except ModelCatalogSourceError as exc:
        if url is None:
            await _record_failure(str(exc))
        raise

    projected = project(raw)
    async with async_session() as db:
        row = await _row_for_update(db)
        changed = row.content_sha256 != sha256
        now = datetime.now(UTC)
        if url is not None:
            # The deployment's own file is stored as NULL, so a later change of it follows. LiteLLM's is
            # stored as named: that is what has it read again on the schedule (:func:`source_configured`).
            deployment = (settings.model_prices_git_sync_url or "").strip()
            row.source_url = None if deployment and source == deployment else source
        elif chosen and not row.source_url and not (settings.model_prices_git_sync_url or "").strip():
            row.source_url = DEFAULT_SOURCE_URL
        if changed:
            row.entries = projected
            row.content_sha256 = sha256
            row.model_count = len(projected)
        row.fetched_from = raw_url
        row.fetched_at = now
        row.last_attempt_at = now
        row.last_error = None
        await db.commit()
    install(projected, sha256)
    return CatalogPull(raw=raw, sha256=sha256, fetched_from=raw_url, model_count=len(projected), changed=changed)


async def _record_failure(message: str) -> None:
    from app.core.database import async_session

    try:
        async with async_session() as db:
            row = await _row_for_update(db)
            row.last_attempt_at = datetime.now(UTC)
            row.last_error = message[:_MAX_ERROR_LENGTH]
            await db.commit()
    except Exception:
        logger.warning("Could not record the model catalog read failure", exc_info=True)


async def refresh_model_catalog() -> bool:
    """Load the stored catalog into this process when it changed; whether it did.

    One indexed read of the singleton's SHA-256 when nothing changed. No stored
    catalog leaves this process's as it is.
    """
    from app.core.database import async_session
    from app.models.model_catalog import ModelCatalog

    async with async_session() as db:
        sha256 = (await db.execute(select(ModelCatalog.content_sha256).limit(1))).scalar_one_or_none()
        if sha256 is None or sha256 == _snapshot.sha256:
            return False
        stored = (await db.execute(select(ModelCatalog.entries).limit(1))).scalar_one_or_none()
    if not isinstance(stored, dict):
        return False
    install(stored, sha256)
    logger.info("Loaded the model catalog (%d models)", len(stored))
    return True
