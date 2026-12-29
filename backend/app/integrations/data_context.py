# SPDX-License-Identifier: Apache-2.0

"""The data-security platforms that give the CTEM loop a data context (#3879, #6760).

A provider declares here, when its package is imported, the module that opens it.
``app.services.ctem.cases.data_context_loop`` reads every declared provider the caller may use
and names none.

Light on purpose (no service import): the module is named, and only imported when a case
asks for its data context. It holds one coroutine,
``open_data_context(db, integration, token)``: a ``ctem_data_context.DataContextProvider``
over *integration*, with the *token* already minted for the caller.
"""

from __future__ import annotations

_OPENERS: dict[str, str] = {}


def register_data_context(provider: str, module: str) -> None:
    """Declare the *module* that opens *provider*. Idempotent (last wins)."""
    _OPENERS[provider] = module


def data_context_openers() -> dict[str, str]:
    """The opening module of every declared provider."""
    return dict(_OPENERS)
