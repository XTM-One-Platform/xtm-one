# SPDX-License-Identifier: Apache-2.0

"""Live progress of a platform import run in the background (#5216).

A reader of a platform (``organization_context_microsoft`` and the others) says what it reads
with :func:`page`: the phase (``devices``, ``software``, ``vulnerabilities``, ``owners``) and the
rows its last page brought. The background import job (``organization_import_jobs``) sets a
:class:`Progress` in :data:`CURRENT` for its run and writes it on the job's record, which the
Sources and syncs table reads. Outside a job (the scheduled syncs, the tests) nothing is set and
:func:`page` does nothing: a reader never depends on it.
"""

from __future__ import annotations

import time
from contextvars import ContextVar
from dataclasses import dataclass, field


@dataclass
class Progress:
    """What a run read so far: its phase, the pages and rows of that phase, and the rows of every phase."""

    phase: str = "reading"
    pages: int = 0
    rows: int = 0
    total_rows: int = 0
    #: When the progress last moved (monotonic seconds).
    moved_at: float = field(default_factory=time.monotonic)

    def as_dict(self) -> dict[str, int | str]:
        return {"phase": self.phase, "pages": self.pages, "rows": self.rows, "total_rows": self.total_rows}


#: The progress of the import job running in this task, ``None`` outside one.
CURRENT: ContextVar[Progress | None] = ContextVar("import_progress", default=None)


def phase(name: str) -> None:
    """Start the phase *name*: its pages and rows count from zero. Nothing outside a job."""
    progress = CURRENT.get()
    if progress is None or progress.phase == name:
        return
    progress.phase, progress.pages, progress.rows = name, 0, 0
    progress.moved_at = time.monotonic()


def page(name: str, rows: int) -> None:
    """One page of *rows* read in phase *name* (empty: the current phase). Nothing outside a job."""
    progress = CURRENT.get()
    if progress is None:
        return
    if name:
        phase(name)
    progress.pages += 1
    progress.rows += max(0, rows)
    progress.total_rows += max(0, rows)
    progress.moved_at = time.monotonic()
