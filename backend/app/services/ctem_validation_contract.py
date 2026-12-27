# SPDX-License-Identifier: Apache-2.0

"""What a validation platform is to the re-test of a CTEM case: its contract (#6849).

``services/ctem_case_retest.py`` scopes, launches and watches the re-tests on any platform and never names one:
each platform registers itself (:mod:`app.integrations.validation_platforms`) and serves a
:class:`RetestAdapter`, the ``RETEST`` attribute of the module it names.
"""

from __future__ import annotations

import importlib
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.integrations.validation_platforms import ValidationPlatform, validation_platforms

PASSED, FAILED, INCONCLUSIVE = "passed", "failed", "inconclusive"
#: The HTTP statuses that say a request was refused before anything ran. A timeout (408) says nothing.
_REFUSED = re.compile(r"\b4(?!08)\d\d\b")


class RetestError(Exception):
    """Why a re-test cannot be scoped or read, in words the agent can act on."""


@dataclass(frozen=True)
class RetestScope:
    """What a launch really runs, read on the platform just before it is asked or started."""

    #: What is replayed, in words a person reads.
    target: str
    #: The machines it runs on, by name: all of them, whatever the case holds.
    assets: tuple[str, ...]
    #: What the platform needs to launch it and to read its result; kept on the validation entry.
    check: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RetestLaunch:
    """The answer to a launch: a run id, a refusal, or a launch nobody knows the state of."""

    ref: str = ""
    error: str = ""
    #: The platform may have started it although no usable answer came back: never launched again.
    unknown: bool = False


@dataclass(frozen=True)
class RetestResult:
    """A finished run, as the platform reports it for the finding re-tested."""

    result: str
    detail: str = ""


class RetestAdapter(Protocol):
    """The three reads and the one launch of a platform. Each raises :class:`RetestError` when it cannot be read."""

    async def scope(self, token: str, evidence: Mapping[str, Any]) -> RetestScope: ...

    async def launch(self, token: str, check: Mapping[str, Any]) -> RetestLaunch: ...

    async def result(
        self, token: str, ref: str, check: Mapping[str, Any], *, finding: str, integration_id: str
    ) -> RetestResult | None:
        """The result of run *ref* for *finding*, ``None`` while it runs."""
        ...


def platforms() -> dict[str, ValidationPlatform]:
    """Every validation platform, by provider key."""
    from app.services import integration_tools  # noqa: F401  # imports every provider package, which registers

    return validation_platforms()


def platform_of(provider: str | None) -> ValidationPlatform | None:
    """The platform *provider* names, ``None`` for any other source."""
    return platforms().get((provider or "").strip().lower())


def adapter_of(platform: ValidationPlatform) -> RetestAdapter:
    """The adapter *platform* declares."""
    found: RetestAdapter = importlib.import_module(platform.module).RETEST
    return found


def failed_launch(error: str) -> RetestLaunch:
    """The launch an *error* text describes: refused when it names a 4xx, else unknown (pure)."""
    return RetestLaunch(error=error, unknown=_REFUSED.search(error or "") is None)
