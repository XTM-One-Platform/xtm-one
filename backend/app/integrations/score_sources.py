# SPDX-License-Identifier: Apache-2.0

"""The integrations whose CVE scores an administrator may use for signal scoring (#7563).

A provider that holds the CVSS, EPSS and KEV of a CVE registers, when it is imported, the module that reads
them; the scope gate reads through that module and names no provider. Registering gives nothing by itself: a
connection is read only once an administrator turned :data:`SIGNAL_SCORING_FIELD` on for it.

Light on purpose (no service import), like ``attack_knowledge``: the module is named, and only imported when
a score is read.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from importlib import import_module
from typing import Any, Final, Protocol, cast

#: The connection option an administrator turns on, and the value that means on. Anything else is off.
SIGNAL_SCORING_FIELD: Final = "use_for_signal_scoring"
SIGNAL_SCORING_ON: Final = "on"


@dataclass(frozen=True)
class CveScores:
    """What a source holds on the CVEs asked: the highest CVSS and EPSS, and whether one is in CISA KEV."""

    cvss: float | None = None
    #: The CVSS major version (``4``, ``3``, ``2``), ``\"\"`` when unknown.
    cvss_version: str = ""
    epss: float | None = None
    kev: bool = False


class ScoreSource(Protocol):
    """What the registered module holds."""

    async def signal_scores(
        self, token: str, cves: Sequence[str], *, needs: Collection[str], timeout: float
    ) -> tuple[CveScores, bool]:
        """The scores *needs* names (``cvss``, ``epss``) on *cves*, with KEV, and whether every read answered.

        Never raises. A CVE a source does not score is answered without one.
        """


_REGISTERED: dict[str, str] = {}


def register_score_source(provider: str, module: str) -> None:
    """Register the *module* reading CVE scores for *provider*. Idempotent (last wins)."""
    _REGISTERED[provider] = module


def score_source_providers() -> tuple[str, ...]:
    """The providers a connection of may be used for signal scoring."""
    from app.services import integration_tools  # noqa: F401  # imports every provider, which registers

    return tuple(_REGISTERED)


def score_source(provider: str) -> ScoreSource:
    return cast(ScoreSource, import_module(_REGISTERED[provider]))


def turned_on(extra_config: Any) -> bool:
    """Whether a connection's stored options turn signal scoring on (pure); off when nothing was stored."""
    value = extra_config.get(SIGNAL_SCORING_FIELD) if isinstance(extra_config, dict) else None
    return isinstance(value, str) and value.strip().lower() == SIGNAL_SCORING_ON
