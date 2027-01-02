# SPDX-License-Identifier: Apache-2.0

"""The entry of its source a finding sits on, and the branch that entry scans, kept at a new sighting (#7583)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

#: The evidence key of the source's own id of the entry (repository, branch, image) a finding sits on (#6580).
ENTRY = "source_entry"
#: The evidence key of the repository branch that entry scans, when the source gives it (#7583).
BRANCH = "source_branch"


def carry(before: Mapping[str, Any], merged: dict[str, Any]) -> None:
    """Keep on *merged*, a new sighting on the same entry, the branch read before when this one names none."""
    if before.get(BRANCH) and not merged.get(BRANCH) and before.get(ENTRY) and before[ENTRY] == merged.get(ENTRY):
        merged[BRANCH] = before[BRANCH]
