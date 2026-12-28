# SPDX-License-Identifier: Apache-2.0

"""How Microsoft Sentinel connects."""

from __future__ import annotations

from app.integrations.connection_adapter import ConnectionAdapter


async def _forget_delegated_tokens(holder: str) -> None:
    from app.integrations.providers.entra_delegated_tokens import forget_delegated_tokens

    await forget_delegated_tokens(holder)


ADAPTER = ConnectionAdapter(forget_delegated_tokens=_forget_delegated_tokens)
