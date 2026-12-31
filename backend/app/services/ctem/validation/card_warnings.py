# SPDX-License-Identifier: Apache-2.0

"""Warnings on a validation card."""

from __future__ import annotations

import contextvars

#: The warnings of the last :func:`apply_errors` of this task, for the work item write (#6185).
LAST_WARNINGS: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar("ctem_healthcheck_warnings", default=())


#: The healthcheck type OpenAEV raises for an expectation no collector answers (#6171).
COLLECTOR_CHECK = "security_system_collector"


def add_warning(text: str) -> None:
    """Leave a write warning for the filing agent, read by :func:`take_warnings`; once for a card completed twice."""
    if text not in LAST_WARNINGS.get():
        LAST_WARNINGS.set((*LAST_WARNINGS.get(), text))
