# SPDX-License-Identifier: Apache-2.0

"""The platforms that can re-test what a CTEM case holds (#6849).

A provider package registers its platform here when it is imported. The case loop, the case re-test and the
watch read this list and name no provider: a rule that differs from one platform to another is a field.

Light on purpose (no service import): the *module* declaring the adapter (a ``RETEST`` attribute, an
:class:`app.services.ctem.core.validation_contract.RetestAdapter`) is named, and only imported when it is used.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ValidationPlatform:
    """What the case loop needs to know of a validation platform."""

    provider: str
    label: str
    #: The default when it is connected. It keeps its own launch path and its own results, so it has no adapter.
    native: bool = False
    #: The module declaring its ``RETEST`` adapter; empty for the native one.
    module: str = ""
    #: The agent tool that starts the same test: an agent this tool is withheld from starts none from a case either.
    launch_tool: str = ""
    #: Its tests measure the controls, never the weakness: a pass proves a mitigation, not a fix.
    controls_only: bool = False


_PLATFORMS: dict[str, ValidationPlatform] = {}


def register_validation_platform(platform: ValidationPlatform) -> None:
    """Register *platform*. Idempotent (last wins)."""
    _PLATFORMS[platform.provider] = platform


def validation_platforms() -> dict[str, ValidationPlatform]:
    """Every registered platform, by provider key."""
    return dict(_PLATFORMS)
