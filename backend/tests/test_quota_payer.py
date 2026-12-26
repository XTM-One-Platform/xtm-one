# SPDX-License-Identifier: Apache-2.0
"""The owner of an agent pays its agentic quota (#4093), company-managed agents and accountless calls included (#6650)."""

from __future__ import annotations

import ast
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.quota import (
    OWNER_QUOTA_EXCEEDED_MESSAGE,
    PLATFORM_QUOTA_EXCEEDED_MESSAGE,
    QuotaExceededError,
    quota_payer,
    quota_refusal_text,
)

OWNER = uuid.uuid4()
USER = uuid.uuid4()
CARRIER = uuid.uuid4()
DB: Any = SimpleNamespace()
APP = Path(__file__).resolve().parents[1] / "app"


def _agent(owner: Any = OWNER, company: bool = False, builtin: bool = False) -> SimpleNamespace:
    return SimpleNamespace(user_id=owner, is_company_managed=company, is_builtin=builtin)


async def test_shared_agent_is_charged_to_its_owner() -> None:
    assert await quota_payer(DB, _agent(), USER) == OWNER


async def test_owner_type_follows_the_acting_id() -> None:
    assert await quota_payer(DB, _agent(), str(USER)) == str(OWNER)
    assert isinstance(await quota_payer(DB, _agent(), USER), uuid.UUID)


@pytest.mark.parametrize("builtin", [False, True], ids=["owned", "built-in"])
async def test_a_carrier_pays_before_the_owner_and_the_user(monkeypatch: pytest.MonkeyPatch, builtin: bool) -> None:
    from app.services import agent_carriers

    async def carried(_db: Any, usage: Any) -> dict[Any, uuid.UUID]:
        return dict.fromkeys(usage, CARRIER)

    monkeypatch.setattr(agent_carriers, "carriers", carried)
    agent = _agent(builtin=builtin)
    agent.id = OWNER
    assert await quota_payer(DB, agent, USER) == CARRIER
    assert await quota_payer(DB, agent, "anonymous") == str(CARRIER)
    # A call with no agent has no carrier.
    assert await quota_payer(DB, None, USER) == USER


async def test_own_agent_charges_its_owner_unchanged() -> None:
    assert await quota_payer(DB, _agent(), OWNER) is OWNER
    assert await quota_payer(DB, _agent(), str(OWNER)) == str(OWNER)


async def test_company_managed_agent_is_charged_to_its_owner() -> None:
    assert await quota_payer(DB, _agent(company=True), USER) == OWNER


async def test_a_call_with_no_account_is_charged_to_the_owner() -> None:
    assert await quota_payer(DB, _agent(), None) == OWNER
    assert await quota_payer(DB, _agent(), "anonymous") == str(OWNER)
    assert await quota_payer(DB, _agent(company=True), "mcp-global") == str(OWNER)


@pytest.mark.parametrize("acting", [USER, str(USER), None, "anonymous"], ids=["uuid", "text", "none", "anonymous"])
async def test_a_built_in_agent_never_charges_the_seed_administrator(acting: Any) -> None:
    assert await quota_payer(DB, _agent(builtin=True, company=True), acting) == acting


async def test_agent_without_owner_or_missing_agent() -> None:
    assert await quota_payer(DB, _agent(owner=None), USER) == USER
    assert await quota_payer(DB, None, USER) == USER


def test_the_refusal_says_whose_quota_it_is_without_its_figures() -> None:
    spent = QuotaExceededError("agentic", 1234, 1240, "monthly", note="1200 agentic + 40 sandbox")
    ceiling = QuotaExceededError("agentic", 1234, 1240, "monthly", platform_wide=True)
    assert quota_refusal_text(spent, OWNER, str(OWNER)) == str(spent)
    assert quota_refusal_text(spent, OWNER, OWNER, own="yours") == "yours"
    assert quota_refusal_text(spent, None, None, own="yours") == "yours"
    others = {
        quota_refusal_text(exc, OWNER, reader, own="yours") for exc in (spent, ceiling) for reader in (USER, None)
    }
    assert others == {OWNER_QUOTA_EXCEEDED_MESSAGE, PLATFORM_QUOTA_EXCEEDED_MESSAGE}
    assert not any("1234" in text or "1240" in text or "yours" in text for text in others)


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
        "api/v1/public_chat.py",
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
