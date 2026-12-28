# SPDX-License-Identifier: Apache-2.0

"""What a source read on the schedule answers: its contract (#6849).

A provider serves a :class:`SourceReading`, the ``READING`` attribute of the module its declaration names
(``scheduled_read`` of :func:`app.integrations.signal_sources.register_signal_sources`).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from app.services.ctem_code_findings import FindingSpec

#: The kind of every source read on the schedule, as the signal sources dialog lists it (``<provider>:sync``).
SOURCE_KIND = "sync"


class CutReadError(Exception):
    """A read that failed or went past its bound: it records and closes nothing."""


def text_of(value: Any) -> str:
    """A value of a source as one line of text; empty for ``None`` (pure)."""
    return " ".join(str(value if value is not None else "").split())


@dataclass(frozen=True)
class Observation:
    """What a source says of a finding without proving it gone: a note on its case, once per wording and evidence.

    *reason* is what a person reads: words and names. The ids the source knows go in *evidence*, kept, never shown.
    """

    external_id: str
    reason: str
    evidence: Mapping[str, Any] = field(default_factory=dict)


@dataclass
class SourceRead:
    """What one read answers. ``findings``: per spec name, per group (one finding each), the finding or nothing."""

    findings: dict[str, dict[str, list[dict[str, Any]]]] = field(default_factory=dict)
    observations: list[Observation] = field(default_factory=list)
    #: Why the read is not whole. Any entry voids the read.
    errors: list[str] = field(default_factory=list)

    def add(self, spec: str, finding: dict[str, Any]) -> None:
        """Record *finding* (its ``external_id`` is ``<group>:<id>``) under *spec*."""
        self.findings.setdefault(spec, {})[finding["external_id"].split(":", 1)[0]] = [finding]

    def gone(self, spec: str, external_id: str) -> None:
        """The source proved the finding *external_id* gone."""
        self.findings.setdefault(spec, {}).setdefault(external_id.split(":", 1)[0], [])


#: ``(credential, paths included, integration id) -> read``.
Reader = Callable[[str, tuple[str, ...], str], Awaitable[SourceRead]]


@dataclass(frozen=True)
class SourceReading:
    """One source read on the schedule."""

    provider: str
    #: Per spec name, how its findings become signals.
    specs: Mapping[str, FindingSpec]
    read: Reader

    @property
    def paths(self) -> tuple[str, ...]:
        """Every trigger path the source feeds."""
        return tuple(dict.fromkeys(spec.trigger_path for spec in self.specs.values()))
