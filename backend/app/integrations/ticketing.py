# SPDX-License-Identifier: Apache-2.0

"""The providers a CTEM case can keep its ticket in (#6760).

A provider package that is a ticketing system registers here, when it is imported,
the module that declares it: a ``TICKETING`` attribute, an instance of
:class:`app.services.ctem.ticketing.ticket_contract.TicketingProvider` holding its limits, its
priorities, its ticket keys and its adapter. The ticketing sync reads the declaration
and names no provider.

Light on purpose (no service import): the module is named, and only imported by
``ctem_ticket_contract.ticketing_providers`` when a ticket is read or written.
"""

from __future__ import annotations

#: The fix code of a target whose account may not open a ticket there, whatever the system: stored on the
#: cases and worded by the UI, so its value never changes.
CREATE_PERMISSION_CODE = "grant_jira_create_permission"

_MODULES: dict[str, str] = {}


def register_ticketing(provider: str, module: str) -> None:
    """Register the *module* declaring *provider* as a ticketing system. Idempotent (last wins)."""
    _MODULES[provider] = module


def ticketing_modules() -> dict[str, str]:
    """Every registered declaring module, by provider."""
    return dict(_MODULES)
