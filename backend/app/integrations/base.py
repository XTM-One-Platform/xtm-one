# SPDX-License-Identifier: Apache-2.0

"""Base integration class – contract for external service integrations.

OAuth credentials are stored per-integration in the database.
OAuthDefaults provides default URLs/scopes for pre-filling the UI.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.tools.base import CallableToolExecutor, ToolDefinition


#: Key of a run's scope (the ``scope_headers`` a provider build mirrors its
#: write context into): set to the id of a context the run was writing into and
#: that the service rejected. Nothing may be written until another one is chosen.
RUN_CONTEXT_LOST = "x-run-context-lost"

#: Key of a run's scope set when the scope was restored from the checkpoint of
#: an attempt the engine lost (#4036): the write context it names was chosen by
#: that attempt. A provider never replaces such a context on its own when the
#: service rejects it: it refuses until another one is chosen.
RUN_CONTEXT_RESTORED = "x-run-context-restored"

#: The keys of a run's scope that name a write context a provider chose for the
#: run (``register_run_scope_key``), plus :data:`RUN_CONTEXT_LOST`. Only these
#: are kept with a run's checkpoint and restored when it resumes (#4036): the
#: rest of a scope (request headers, a bearer) never leaves the process.
_RUN_SCOPE_KEYS: set[str] = {RUN_CONTEXT_LOST}


def register_run_scope_key(key: str) -> None:
    """Declare *key* of a run's scope as a write context kept across a resume."""
    _RUN_SCOPE_KEYS.add(key)


def persisted_run_scope(scope: object) -> dict[str, str]:
    """The part of a run's *scope* kept with its checkpoint: its write contexts alone."""
    if not isinstance(scope, dict):
        return {}
    return {k: v for k, v in scope.items() if k in _RUN_SCOPE_KEYS and isinstance(v, str) and v}


def restore_run_scope(scope: dict[str, str], saved: object) -> dict[str, str]:
    """Put the write contexts a lost attempt *saved* back into *scope*, before the tools are built.

    Returns what was restored (empty: nothing saved). The scope is then marked
    :data:`RUN_CONTEXT_RESTORED`, so a provider never replaces a restored context
    on its own when the service rejects it.
    """
    # Filtered when it was written (the provider that declares its key had built
    # the run's tools by then); here a provider module may not be imported yet.
    restored = (
        {k: v for k, v in saved.items() if isinstance(k, str) and isinstance(v, str) and v}
        if isinstance(saved, dict)
        else {}
    )
    restored.pop(RUN_CONTEXT_RESTORED, None)
    if restored:
        scope.update(restored)
        scope[RUN_CONTEXT_RESTORED] = "1"
    return restored


@dataclass
class OAuthDefaults:
    """Default OAuth configuration for a provider (URLs and scopes)."""

    authorize_url: str
    token_url: str
    scopes: list[str]


class BaseIntegration(ABC):
    """Base class for all external service integrations."""

    provider_name: str
    display_name: str
    icon: str
    description: str
    auth_types: list[str] = ["oauth"]

    @abstractmethod
    def get_oauth_defaults(self) -> OAuthDefaults | None:
        """Return default OAuth URLs/scopes, or None if non-OAuth."""
        raise NotImplementedError

    @abstractmethod
    async def validate_connection(self, token: str) -> bool:
        """Test if the provided credential is valid."""
        raise NotImplementedError

    @abstractmethod
    async def get_user_info(self, token: str) -> dict:
        """Retrieve basic user/account info for display."""
        raise NotImplementedError

    def build_tools(
        self, token: str, executor: CallableToolExecutor
    ) -> list[ToolDefinition]:
        """Build provider-specific tools. Override in subclasses."""
        return []
