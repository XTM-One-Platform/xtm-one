# SPDX-License-Identifier: Apache-2.0

"""How LM Studio connects."""

from __future__ import annotations

from app.integrations.connection_adapter import ConnectionAdapter


def _register() -> None:
    import app.integrations.providers.lmstudio  # noqa: F401 - registers on import


ADAPTER = ConnectionAdapter(register=_register)
