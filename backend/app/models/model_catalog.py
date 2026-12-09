# SPDX-License-Identifier: Apache-2.0

"""Model catalog: the LiteLLM model map read from a GitHub file, kept in the database.

One row (the singleton index). ``source_url`` is the GitHub file an
administrator named in Settings > Usage and quotas > Model pricing (NULL: the
built-in LiteLLM file, ``app.llm.model_catalog.DEFAULT_SOURCE_URL``). The other
columns are the last catalog read: ``entries`` keeps, per model key, only the
fields the platform reads at runtime (``mode`` and the token limits,
``app.llm.model_catalog.CATALOG_FIELDS``); the prices go to
``llm_model_prices``. Every process loads ``entries`` into memory and reloads
it when ``content_sha256`` changes (``app.llm.model_catalog``).
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import DateTime, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSON, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class ModelCatalog(Base):
    __tablename__ = "model_catalog"
    __table_args__ = (Index("ix_model_catalog_singleton", text("(true)"), unique=True),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    #: The GitHub file an administrator chose; NULL = the built-in LiteLLM file.
    source_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    #: Where the stored catalog was read from (the raw file URL).
    fetched_from: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    #: SHA-256 of the file read: each process reloads ``entries`` when it changes.
    content_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: ``{model key: {mode, max_input_tokens, max_output_tokens, max_tokens}}``.
    entries: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    model_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: The last read attempt and, when it failed, why (shown in Settings).
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )
