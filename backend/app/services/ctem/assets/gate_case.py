# SPDX-License-Identifier: Apache-2.0

"""The case a gate item is about."""

from __future__ import annotations

import uuid

#: The work item keys of the gates that decide or mobilize a case's remediation,
#: each followed by the case id (builtin_agents.CTEM_*_GATE_PREFIXES).
GATE_KEY_PREFIXES: tuple[str, ...] = (
    "ctem:remediation:",
    "ctem:f1:case-mobilize:",
    "ctem:f2:mobilize:",
)


def case_id_of(correlation_key: object) -> uuid.UUID | None:
    """The case id of a remediation or mobilize gate key, else ``None`` (pure)."""
    if not isinstance(correlation_key, str):
        return None
    key = correlation_key.strip()
    for prefix in GATE_KEY_PREFIXES:
        if key.startswith(prefix):
            try:
                return uuid.UUID(key[len(prefix) :].strip())
            except ValueError:
                return None
    return None
