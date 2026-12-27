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

"""What a knowledge base source declares, and how it is read.

One module per source (``kb_source_<source>.py``) speaks that source's API and
declares a :class:`KBSource`; ``kb_source_registry`` lists them. The sync engine
(``kb_sync``), its scheduler and the routes read the declaration and never name
a source.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar

if TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.knowledge_base import KBSyncSource, KnowledgeBase


class KBSyncTotalFailureError(RuntimeError):
    """Every page of a sync failed: what each one answered, in one message."""


@dataclass(frozen=True, slots=True)
class SyncRequest:
    """One sync of a source, in the session it runs in."""

    db: AsyncSession
    kb: KnowledgeBase
    user_id: uuid.UUID | str
    #: The settings of the sync source (``KBSyncSource.config``).
    config: dict[str, Any]
    source_id: str | None = None
    integration_id: str | None = None
    statement_timeout_secs: int | None = None
    #: Filled with the pages that no longer exist, before anything is raised,
    #: for a source that ``tracks_missing_pages``.
    missing_pages: list[str] | None = None

    def flag(self, key: str) -> bool:
        """A yes/no setting, stored as text by the source's form."""
        return str(self.config.get(key, "")).lower() in ("true", "1", "yes")


@dataclass(frozen=True, slots=True)
class SyncResult:
    document_ids: list[str]
    #: The pages that could not be read in a sync that succeeded as a whole.
    page_error_count: int = 0


class KBSource:
    """One kind of source. A class attribute left alone says "nothing special"."""

    #: The value stored in ``KBSyncSource.source_type``.
    source_type: ClassVar[str]
    #: What the source is called in a log.
    label: ClassVar[str]
    #: The integration provider it reads through; ``None`` reads the public web.
    provider: ClassVar[str | None] = None
    #: Whether the sync applies the ``folder_paths`` / ``exclude`` scope of the
    #: config, which ``update_knowledge_base_source`` may then set.
    scoped_by_folder: ClassVar[bool] = False
    #: Whether a page that stays gone is skipped on its own, instead of
    #: failing or warning at every sync. The methods below are then called.
    tracks_missing_pages: ClassVar[bool] = False

    async def sync(self, request: SyncRequest) -> SyncResult:
        raise NotImplementedError

    def is_permanent_error(self, message: str) -> bool:
        """Whether a failed sync's *message* (lower case) names a resource that is gone for good.

        "404 Not Found" and "410 Gone" are, for every source; a source adds
        the forms only its own API uses.
        """
        return False

    def has_missing_page_state(self, config: dict[str, Any]) -> bool:
        """Whether an earlier sync left counters or skipped pages in *config*."""
        return False

    def rechecks_missing_pages(self, config: dict[str, Any]) -> bool:
        """Whether the sync *config* starts reads the skipped pages again."""
        return False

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
        """Count the *missing* pages in the source's config; the pages skipped from now on."""
        return []

    def missing_pages_alert(self, page_ids: list[str]) -> tuple[str, str]:
        """What the owner reads when *page_ids* are skipped: the activity's detail, the notification."""
        raise NotImplementedError

    def reset_missing_pages(self, source: KBSyncSource) -> None:
        """Forget the counters and the skipped pages (force re-sync, source enabled again)."""
