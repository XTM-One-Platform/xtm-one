# SPDX-License-Identifier: Apache-2.0

"""#7180: ``update_ctem_case`` sets the priority of a case, with a reason."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_case import CtemCaseEvent
from app.services.organization import profile as org_context
from tests.test_ctem_case_tools import env  # noqa: F401  (fixture)


async def test_the_tool_sets_the_priority_and_answers_it(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    hours = SimpleNamespace(p1=24, p2=72, p3=720)

    async def _profile(*_a: Any, **_kw: Any) -> tuple[None, Any]:
        return None, SimpleNamespace(prioritization_policy=SimpleNamespace(sla_hours=hours))

    monkeypatch.setattr(org_context, "current_profile", _profile)
    env.case.severity = "P3"
    refused = await env.call("update_ctem_case", case_id=str(env.case.id), priority="P2")
    assert refused.startswith("Refused:") and "needs a reason" in refused
    assert env.case.severity == "P3"

    answer = await env.call("update_ctem_case", case_id=str(env.case.id), priority="P2", reason="two hosts are hit")
    updated = json.loads(answer)["updated"]
    assert updated["changed"] == ["priority"] and updated["priority"] == "P2", answer
    notes = [r.reason for r in env.db.added if isinstance(r, CtemCaseEvent) and r.kind == "note"]
    assert notes == ["Priority P3 -> P2: two hosts are hit"]
