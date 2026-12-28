# SPDX-License-Identifier: Apache-2.0

"""A read-only check of the Remediation Coordinator is a finding, never a ticket (#7188).

Its output had ``actions`` alone, whose ``mode`` is required: a check came back as a
``ticket`` with an empty draft, and ROI counted one ``remediation_ticket_drafted`` for it.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from jsonschema import Draft202012Validator

from app.agents.builtin_roi_units import with_builtin_roi_unit
from app.services import roi
from app.services.builtin_tools import build_sub_agent_tools
from app.services.structured_output import validate_and_parse

_SLUG = "ctem-remediation-coordinator"
_SEED = Path(__file__).resolve().parents[1] / "app/agents/seed_data"


def _schema() -> dict[str, Any]:
    schema = json.loads((_SEED / f"agent_output_schema/{_SLUG}.json").read_text("utf-8"))
    seeded = with_builtin_roi_unit(_SLUG, schema)
    assert seeded is not None
    return seeded


def _errors(output: dict[str, Any]) -> list[str]:
    return [e.message for e in Draft202012Validator(_schema()).iter_errors(output)]


def _units(output: dict[str, Any]) -> int:
    declaration = roi.unit_declaration(_schema())
    assert declaration is not None
    return roi.count_units(declaration, output)


def _finding(n: int, **extra: str) -> dict[str, str]:
    return {"title": f"Check {n}", "asset": f"host-{n}", "evidence": f"EDR record {n}: silent " + "x" * 400, **extra}


def _action(mode: str, **extra: object) -> dict[str, object]:
    return {
        "title": "Upgrade the browser",
        "asset": "host-1",
        "change": "upgrade",
        "evidence": "inventory",
        "owner_role": "IT",
        "mode": mode,
        "ticket_draft": "Upgrade the browser on host-1",
        "retest": "version inventory",
        **extra,
    }


_READ_ONLY: dict[str, Any] = {
    "actions": [],
    "findings": [_finding(1), _finding(2, retest="read it again"), _finding(3)],
}


def test_a_read_only_answer_passes_and_counts_no_unit() -> None:
    assert _errors(_READ_ONLY) == []
    assert _units(_READ_ONLY) == 0


def test_a_ticket_beside_findings_counts_one_unit() -> None:
    output = {"actions": [_action("ticket")], "findings": [_finding(1), _finding(2)]}
    assert _errors(output) == []
    assert _units(output) == 1


@pytest.mark.parametrize("mode", ["ticket", "applied_change", "proposed_change", "both"])
def test_an_output_without_findings_still_passes(mode: str) -> None:
    change = {
        "integration": "edr: lab",
        "kind": "detection_rule",
        "pushed": "rule",
        "ids": [] if mode == "proposed_change" else ["r-1"],
        "rollback": "delete r-1",
    }
    output = {"actions": [_action(mode, **({} if mode == "ticket" else {"applied_change": change}))]}
    assert _errors(output) == []
    assert _units(output) == 1


def test_a_finding_carries_no_action_field() -> None:
    assert _errors({"actions": [], "findings": [_finding(1, mode="ticket")]})
    assert _errors({"actions": [], "findings": [{"title": "Check", "asset": "host-1"}]})


def test_the_parsed_answer_keeps_every_finding() -> None:
    assert validate_and_parse(json.dumps(_READ_ONLY), _schema()) == (_READ_ONLY, [])


async def test_the_delegating_agent_receives_the_findings_in_full() -> None:
    store: dict[str, Any] = {}
    built = build_sub_agent_tools(
        MagicMock(),
        user_id=str(uuid.uuid4()),
        parent_agent_id=str(uuid.uuid4()),
        handover_agents=[SimpleNamespace(id=uuid.uuid4(), name="W", slug="w", handover_types={})],
        parent_run_id=str(uuid.uuid4()),
        session_vars=store,
    )
    assert built is not None
    tools = built[1]._handlers
    task_id = str(uuid.uuid4())
    row = {"id": task_id, "status": "completed", "result": json.dumps(_READ_ONLY), "error": None}
    with patch("app.services.sub_agent.get_task_result", AsyncMock(return_value=row)):
        full = await tools["get_full_task_result"](task_id)
        await tools["collect_task_results"](task_id, output_key="findings")
    assert all(json.dumps(finding) in full for finding in _READ_ONLY["findings"])
    assert list(store["$collected"]["findings"].values()) == _READ_ONLY["findings"]


def test_the_persona_sends_a_read_to_findings() -> None:
    text = (_SEED / f"agent_persona/{_SLUG}.md").read_text("utf-8")
    assert "`actions` holds only something to do" in text
    assert "a request that only reads returns its `findings` with `actions: []`" in text
