# SPDX-License-Identifier: Apache-2.0
"""The owner of a shared agent pays its agentic quota (#4093)."""

from __future__ import annotations

import ast
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.services.quota import quota_payer

OWNER = uuid.uuid4()
USER = uuid.uuid4()
APP = Path(__file__).resolve().parents[1] / "app"


def _agent(owner: Any = OWNER, company: bool = False) -> SimpleNamespace:
    return SimpleNamespace(user_id=owner, is_company_managed=company)


def test_shared_agent_is_charged_to_its_owner() -> None:
    assert quota_payer(_agent(), USER) == OWNER


def test_owner_type_follows_the_acting_id() -> None:
    assert quota_payer(_agent(), str(USER)) == str(OWNER)
    assert isinstance(quota_payer(_agent(), USER), uuid.UUID)


def test_own_agent_charges_its_owner_unchanged() -> None:
    assert quota_payer(_agent(), OWNER) is OWNER
    assert quota_payer(_agent(), str(OWNER)) == str(OWNER)


def test_company_managed_agent_keeps_the_acting_person() -> None:
    assert quota_payer(_agent(company=True), USER) == USER


def test_no_account_keeps_the_platform_tiers() -> None:
    assert quota_payer(_agent(), None) is None
    assert quota_payer(_agent(), "anonymous") == "anonymous"
    assert quota_payer(_agent(), "mcp-global") == "mcp-global"


def test_agent_without_owner_or_missing_agent() -> None:
    assert quota_payer(_agent(owner=None), USER) == USER
    assert quota_payer(None, USER) == USER


def _calls(path: Path, name: str) -> list[ast.Call]:
    tree = ast.parse(path.read_text())
    return [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", None)) == name
    ]


def test_every_charging_path_names_the_payer() -> None:
    """Each path that charges or pre-checks an agent's run resolves the payer."""
    for rel in (
        "services/agent_chat.py",
        "services/assignment_engine.py",
        "api/v1/extension.py",
        "api/v1/platform.py",
        "api/v1/a2a_server.py",
    ):
        assert _calls(APP / rel, "quota_payer"), rel


def test_deep_investigation_tool_is_charged_to_the_payer() -> None:
    """The deep_investigation tool of a run charges the run's payer, not the acting person."""
    for rel in ("services/agent_chat.py", "services/assignment_engine.py"):
        builds = _calls(APP / rel, "build_deep_investigation_tool")
        assert builds, rel
        for call in builds:
            assert any(k.arg == "quota_user_id" for k in call.keywords), rel
    turns = _calls(APP / "services/builtin_tools/investigation.py", "run_deep_investigation_turn")
    assert turns and all(any(k.arg == "quota_user_id" for k in c.keywords) for c in turns)


def test_run_agent_chat_charges_and_credits_the_same_payer() -> None:
    source = (APP / "services/agent_chat.py").read_text()
    assert "safe_uuid(user_id), db=db, agent_id=agent.id" not in source
    assert "safe_uuid(user_id), agent.id, db=db, reason=reason" not in source
