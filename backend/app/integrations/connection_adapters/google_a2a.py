# SPDX-License-Identifier: Apache-2.0

"""How a Google A2A partner connects."""

from __future__ import annotations

from app.integrations.connection_adapter import ConnectionAdapter


def _register() -> None:
    import app.integrations.providers.google_a2a  # noqa: F401 - registers on import


ADAPTER = ConnectionAdapter(register=_register)
