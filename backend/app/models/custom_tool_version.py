# SPDX-License-Identifier: Apache-2.0

"""CustomToolVersion model: immutable snapshots of a custom tool.

One series per tool, like :class:`~app.models.skill_version.SkillVersion`:
``version_number`` is monotonic from 1, the highest one is the live tool, and
a rollback is recorded as a new forward version. A snapshot holds what changes
the tool's behaviour (code, parameters, description, language, timeout and
declared tests), never its name, sharing or switches.
"""

import json
import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSON, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class CustomToolVersion(Base):
    """Immutable snapshot for a :class:`~app.models.custom_tool.CustomTool`."""

    __tablename__ = "custom_tool_versions"
    __table_args__ = (
        UniqueConstraint("tool_id", "version_number", name="uq_custom_tool_versions_tool_ver"),
        CheckConstraint("version_number > 0", name="ck_custom_tool_versions_version_positive"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tool_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("custom_tools.id", ondelete="CASCADE"), nullable=False
    )
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)

    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    input_schema: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    js_function: Mapped[str | None] = mapped_column(Text, nullable=True)
    language: Mapped[str] = mapped_column(String(20), nullable=False, default="javascript")
    timeout: Mapped[int] = mapped_column(Integer, nullable=False, default=300)
    test_cases: Mapped[list | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    test_code: Mapped[str | None] = mapped_column(Text, nullable=True)

    author_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    commit_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_locked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )

    @property
    def content(self) -> str:
        """The snapshot as one text document: what the detail and diff views show."""
        sections = [
            ("description", self.description or ""),
            ("language", self.language),
            ("timeout (seconds)", str(self.timeout)),
            ("parameters", _pretty(self.input_schema)),
            ("code", self.js_function or ""),
            ("test cases", _pretty(self.test_cases)),
            ("test code", self.test_code or ""),
        ]
        return "\n\n".join(f"=== {title} ===\n{body}" for title, body in sections)


def _pretty(value: dict | list | None) -> str:
    """Stable JSON, so that a diff shows changes and not a key order."""
    return "" if value is None else json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False)
