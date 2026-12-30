# SPDX-License-Identifier: Apache-2.0

"""Whether a case is about sensor coverage, and its cause."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from app.services.ctem.scoping import coverage_causes


def cause_of_key(keys: Iterable[Any]) -> tuple[str, str] | None:
    for key in keys or ():
        text_ = str(key)
        if text_.startswith(coverage_causes.COVERAGE_CAUSE_PREFIX):
            # The state comes last: a tenant's name (#7326) may hold a slash, a state never does.
            provider, _, state = text_[len(coverage_causes.COVERAGE_CAUSE_PREFIX) :].rpartition("/")
            if provider and state:
                return provider, state
    return None


def is_coverage_case(case: Any) -> bool:
    """Whether *case* restores coverage: its titles count its open devices (#6682, #6683, pure)."""
    return getattr(case, "remediation_kind", None) == "restore_coverage" or cause_of_key(case.keys or []) is not None
