# SPDX-License-Identifier: Apache-2.0

"""Remove the people and the variable values an OpenAEV export of a chained scenario carries.

The export tool asks for no player and no variable value, but OpenAEV writes the
workflow of a chained scenario without reading these two flags. Its ``scenario_workflow``
then holds:

* ``workflow_scope_rule_team_members``: the e-mail and the name of every member of a team
  a scope rule names. Removed: an import creates a missing team empty;
* the label of a scope rule on a player, that player's name or e-mail. Emptied, the
  identifier kept;
* ``scope_variable_value``. Emptied, never null nor absent: OpenAEV stores no null there,
  so an import would fail.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .export_archive import ExportArchiveError, OpenedObjects, object_list, rewrite_export

_TEAM_MEMBERS = "workflow_scope_rule_team_members"
_TEAM_MEMBER = "workflow_scope_rule_team_member"
_LABEL = "workflow_scope_rule_value_label"
_VALUE = "scope_variable_value"


@dataclass
class RemovedPersonalData:
    """How many people and variable values left an export."""

    team_members: int = 0
    player_labels: int = 0
    variable_values: int = 0

    def __bool__(self) -> bool:
        return bool(self.team_members or self.player_labels or self.variable_values)


def _remove(scenario: dict[str, Any]) -> tuple[RemovedPersonalData, bool]:
    """Remove them from *scenario* in place: what left it, and whether it changed at all."""
    removed = RemovedPersonalData()
    opened = OpenedObjects()
    workflow = opened.read(scenario, "scenario_workflow")
    if workflow is None:
        return removed, False
    changed = _TEAM_MEMBERS in workflow
    for team in object_list(workflow, _TEAM_MEMBERS):
        members = team.get(_TEAM_MEMBER) or []
        if not isinstance(members, list):
            raise ExportArchiveError(f"{_TEAM_MEMBER} is not a list")
        removed.team_members += len(members)
    workflow.pop(_TEAM_MEMBERS, None)
    for rule in object_list(workflow, "workflow_scope_rules"):
        on_player = (
            rule.get("workflow_scope_rule_source") == "PLAYER"
            or rule.get("workflow_scope_rule_value_type") == "PLAYER_ID"
        )
        if on_player and rule.get(_LABEL):
            rule[_LABEL] = None
            removed.player_labels += 1
    for variable in object_list(workflow, "workflow_scope_variables"):
        if variable.get(_VALUE) not in (None, ""):
            variable[_VALUE] = ""
            removed.variable_values += 1
    opened.write_back()
    return removed, changed or bool(removed)


def remove_personal_data(data: bytes) -> tuple[bytes, RemovedPersonalData]:
    """*data*, a scenario export archive, without people and variable values, and what left it.

    CPU-bound, and ``ExportArchiveError`` when it cannot be read: see :func:`rewrite_export`.
    """
    removed = RemovedPersonalData()

    def change(scenario: dict[str, Any]) -> bool:
        nonlocal removed
        removed, changed = _remove(scenario)
        return changed

    return rewrite_export(data, change), removed
