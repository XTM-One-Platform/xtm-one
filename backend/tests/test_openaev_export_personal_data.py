# SPDX-License-Identifier: Apache-2.0

"""People and variable values leave every export of a chained OpenAEV scenario (#6686)."""

from __future__ import annotations

import copy
import io
import json
import zipfile
from typing import Any

import pytest

from app.integrations.providers.openaev.export_archive import ExportArchiveError
from app.integrations.providers.openaev.export_personal_data import RemovedPersonalData, remove_personal_data

_TEAM_ID = "11111111-1111-4111-8111-111111111111"
_PLAYER_ID = "22222222-2222-4222-8222-222222222222"


def _rule(source: str, value: str, kind: str, label: str | None) -> dict[str, Any]:
    return {
        "workflow_scope_rule_source": source,
        "workflow_scope_rule_value": value,
        "workflow_scope_rule_value_type": kind,
        "workflow_scope_rule_value_label": label,
    }


def _workflow() -> dict[str, Any]:
    return {
        "workflow_steps": [{"step_data": '{"inject_title": "é"}'}],
        "workflow_scope_rules": [
            _rule("TEAM", _TEAM_ID, "TEAM_ID", "Blue team"),
            _rule("PLAYER", _PLAYER_ID, "PLAYER_ID", "Player One"),
            _rule("MANUAL", "lab.example.com", "DOMAIN", None),
        ],
        "workflow_scope_rule_team_members": [
            {
                "workflow_scope_rule_value": _TEAM_ID,
                "workflow_scope_rule_team_member": [
                    {"user_id": "u1", "user_email": "one@example.org", "user_firstname": "Player"},
                    {"user_id": "u2", "user_email": "two@example.org", "user_lastname": "Two"},
                ],
            }
        ],
        "workflow_scope_variables": [
            {
                "scope_variable_key": "token",
                "scope_variable_type": "text",
                "scope_variable_value": "value-of-the-lab",
                "scope_variable_description": "The lab token",
            }
        ],
    }


def _archive(scenario: dict[str, Any]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        info = zipfile.ZipInfo("Lab.json", date_time=(2026, 11, 2, 10, 30, 0))
        info.comment = b"Scenario"
        archive.writestr(info, json.dumps(scenario))
        archive.writestr("documents/a.bin", b"\x00\x01kept")
    return out.getvalue()


def _read(data: bytes) -> dict[str, Any]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.getinfo("Lab.json").comment == b"Scenario"
        assert archive.read("documents/a.bin") == b"\x00\x01kept"
        scenario: dict[str, Any] = json.loads(archive.read("Lab.json"))
        return scenario


@pytest.mark.parametrize("as_text", [False, True])
def test_people_and_variable_values_leave_and_the_rest_stays(as_text: bool) -> None:
    workflow = _workflow()
    scenario: dict[str, Any] = {
        "scenario_injects": [],
        "scenario_workflow": json.dumps(workflow) if as_text else workflow,
    }
    data, removed = remove_personal_data(_archive(scenario))
    assert removed == RemovedPersonalData(team_members=2, player_labels=1, variable_values=1)

    expected = copy.deepcopy(workflow)
    del expected["workflow_scope_rule_team_members"]
    expected["workflow_scope_rules"][1]["workflow_scope_rule_value_label"] = None
    # Empty, neither null nor absent: OpenAEV stores no null there, the import would fail.
    expected["workflow_scope_variables"][0]["scope_variable_value"] = ""
    delivered = _read(data)["scenario_workflow"]
    assert isinstance(delivered, str) is as_text
    assert (json.loads(delivered) if as_text else delivered) == expected


@pytest.mark.parametrize(
    "scenario",
    [
        {"scenario_injects": [{"inject_title": "Plain"}]},
        {"scenario_workflow": None},
        {"scenario_workflow": {"workflow_steps": []}},
        {
            "scenario_workflow": {
                "workflow_scope_rules": [
                    _rule("TEAM", _TEAM_ID, "TEAM_ID", "Blue team"),
                    _rule("PLAYER", _PLAYER_ID, "PLAYER_ID", None),
                ],
                "workflow_scope_variables": [{"scope_variable_key": "k", "scope_variable_value": ""}],
            }
        },
    ],
)
def test_an_export_that_carries_none_is_returned_byte_for_byte(scenario: dict[str, Any]) -> None:
    original = _archive(scenario)
    data, removed = remove_personal_data(original)
    assert data == original
    assert not removed


def test_a_team_without_members_leaves_no_trace_and_counts_nothing() -> None:
    team = {"workflow_scope_rule_value": _TEAM_ID, "workflow_scope_rule_team_member": []}
    data, removed = remove_personal_data(_archive({"scenario_workflow": {"workflow_scope_rule_team_members": [team]}}))
    assert _read(data) == {"scenario_workflow": {}}
    assert not removed


@pytest.mark.parametrize(
    "workflow",
    [
        "{not json",
        [1],
        {"workflow_scope_rule_team_members": "x"},
        {"workflow_scope_rule_team_members": [{"workflow_scope_rule_team_member": "x"}]},
        {"workflow_scope_rules": {"a": 1}},
        {"workflow_scope_variables": ["x"]},
    ],
)
def test_a_workflow_that_cannot_be_read_refuses_the_export(workflow: Any) -> None:
    with pytest.raises(ExportArchiveError):
        remove_personal_data(_archive({"scenario_workflow": workflow}))


def test_an_unreadable_archive_is_refused() -> None:
    with pytest.raises(ExportArchiveError):
        remove_personal_data(b"PK\x03\x04-not-a-zip")
