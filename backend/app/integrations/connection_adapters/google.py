# SPDX-License-Identifier: Apache-2.0

"""How Google Workspace connects."""

from __future__ import annotations

from app.integrations.connection_adapter import ConnectionAdapter

ADAPTER = ConnectionAdapter(
    # Both are needed for a refresh token on every authorization, not the first alone.
    authorize_params={"access_type": "offline", "prompt": "consent"},
)
