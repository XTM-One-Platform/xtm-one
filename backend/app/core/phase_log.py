# SPDX-License-Identifier: Apache-2.0

"""The time of each phase of a request, written to the logs in one line (#4671).

The ``Server-Timing`` header reaches the browser only, never the logs a p90 is read from: a
request that names its phases in its log line names its slow one. Used by the reads #4671 lists
as over 1 s without a diagnosis (``/api/v1/activity/stats``, ``/api/v1/roi``); a fix is chosen
from what these lines show, never before.
"""

from __future__ import annotations

import logging
import time


class PhaseLog:
    """Laps of one request: ``lap(name)`` closes the phase since the previous lap."""

    def __init__(self, label: str) -> None:
        self.label = label
        self.laps: dict[str, float] = {}
        self._started = time.perf_counter()
        self._mark = self._started

    def lap(self, name: str) -> None:
        now = time.perf_counter()
        self.laps[name] = self.laps.get(name, 0.0) + (now - self._mark) * 1000
        self._mark = now

    @property
    def total_ms(self) -> float:
        return (time.perf_counter() - self._started) * 1000

    def line(self, detail: str = "") -> str:
        phases = ", ".join(f"{name} {ms:.0f} ms" for name, ms in self.laps.items())
        suffix = f" ({detail})" if detail else ""
        return f"{self.label} in {self.total_ms:.0f} ms: {phases}{suffix}"

    def log(self, logger: logging.Logger, detail: str = "") -> None:
        logger.info("%s", self.line(detail))
