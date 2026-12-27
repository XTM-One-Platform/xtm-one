# SPDX-License-Identifier: Apache-2.0

"""The integration the ATT&CK knowledge base is read through.

The grounded STIX extraction links names to ATT&CK. The provider that serves ATT&CK
registers, when it is imported, the module that reads it; the extraction reads through
that module and names no provider.

Light on purpose (no service import), like ``ticketing``: the module is named, and only
imported when ATT&CK is read.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any, Protocol, cast


class AttackKnowledge(Protocol):
    """What the registered module holds."""

    #: The official source, read when the deployment configures none.
    DEFAULT_SOURCE_URL: str

    def parse_attack_config(self, token: str) -> tuple[Any, str, str]:
        """``(domains, version, source_url)`` of a compound configuration, sanitized."""

    async def lookup_attack_names(self, names: list[str], *, source_url: str, version: str) -> Any:
        """Names -> their ATT&CK entries, ``None`` when the source cannot be loaded."""

    async def attack_techniques(self, *, source_url: str, version: str) -> Any:
        """Every live technique, ``None`` when the source cannot be loaded."""


_REGISTERED: dict[str, str] = {}


def register_attack_knowledge(provider: str, module: str) -> None:
    """Register the *module* reading ATT&CK for *provider*. Idempotent (last wins)."""
    _REGISTERED[provider] = module


def attack_knowledge_provider() -> tuple[str, AttackKnowledge]:
    """``(provider, module)`` of the integration ATT&CK is read through."""
    from app.services import integration_tools  # noqa: F401  # imports every provider, which registers

    provider, module = next(iter(_REGISTERED.items()))
    return provider, cast(AttackKnowledge, import_module(module))
