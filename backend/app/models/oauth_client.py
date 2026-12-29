# SPDX-License-Identifier: Apache-2.0

"""OAuth 2.1 client registrations for the platform authorization server.

Named ``MCPOAuthClient`` until the A2A partner grant started storing its
credentials in the same table. The class is resource-neutral now; the table
name is deliberately left at ``mcp_oauth_clients`` so this rename needs no
migration.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import DateTime, ForeignKey, String, Text
from sqlalchemy.dialects.postgresql import JSON, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class OAuthClient(Base):
    """An OAuth 2.1 client of this platform's authorization server.

    Several provenances share this table (``services/oauth_client_registry.client_kind``):

    - **MCP clients**, self-registered via ``POST /mcp/oauth/register``
      (RFC 7591) or registered by an administrator, with ``a2a_integration_id`` NULL.
    - **A2A partner credentials**, minted for an ``oauth_a2a`` integration
      and deleted with it (the per-exposure credential is gone, #5257).
    """

    __tablename__ = "mcp_oauth_clients"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)

    client_id: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    client_secret_hash: Mapped[str | None] = mapped_column(String(200), nullable=True)

    client_name: Mapped[str | None] = mapped_column(String(500), nullable=True)
    client_uri: Mapped[str | None] = mapped_column(Text, nullable=True)

    redirect_uris: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    grant_types: Mapped[list] = mapped_column(JSON, nullable=False, default=lambda: ["authorization_code"])
    response_types: Mapped[list] = mapped_column(JSON, nullable=False, default=lambda: ["code"])
    token_endpoint_auth_method: Mapped[str] = mapped_column(String(50), nullable=False, default="none")
    scope: Mapped[str | None] = mapped_column(String(500), nullable=True)

    # An ``oauth_a2a`` integration's credential: one registration per PARTNER
    # rather than per agent, valid on every agent that binds it. That is the
    # accepted widening of the old per-exposure blast radius — a partner
    # integrating with three agents now holds one secret instead of three,
    # which is what makes the credential manageable at all when exposure
    # follows bindings.
    #
    # CASCADE: deleting the integration deletes the credential, so a removed
    # partner relationship cannot leave a usable secret behind.
    a2a_integration_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("integrations.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )

    # When an ``oauth_a2a`` credential's secret was last rotated in place
    # (#105): a regenerate keeps the client id and replaces the hash, so a
    # bearer whose ``iat`` is before this stamp is refused by the task surface.
    # NULL for a credential never rotated since the column exists.
    secret_rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))
