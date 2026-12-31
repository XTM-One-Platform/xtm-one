# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""#7507: a partner task is told which modules refuse the account it acts as, before its first model call."""

from __future__ import annotations

import asyncio
import inspect
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.a2a import partner_modules, partner_owner_reads, run_as
from app.a2a import tasks as task_svc
from app.a2a.partner_scope import (
    PARTNER_PRINCIPAL_PAYLOAD_KEY,
    PARTNER_TASK_PAYLOAD_KEY,
    PartnerPrincipal,
    partner_task_scope,
    queued_partner_principal,
)
from app.services.ctem.scheduling import module_preflight as pf
from tests.a2a_server_stubs import Ctx, FakeDb, agent, drive_executor, exposure, own_dedup_claims, run, task

USER = uuid.UUID(int=1)
OPENCTI, OPENAEV = uuid.UUID(int=2), uuid.UUID(int=3)
BINDINGS = {"opencti": str(OPENCTI), "openaev": str(OPENAEV), "github": str(uuid.UUID(int=4))}


@pytest.fixture
def accounts(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """What each module answers for the user: True, no account; an exception, no answer."""
    state: dict[str, Any] = {"opencti": False, "openaev": True, "asked": []}

    async def _missing(module: str, _integration_id: uuid.UUID, user_id: str) -> bool:
        state["asked"].append((module, user_id))
        answer = state[module]
        if isinstance(answer, Exception):
            raise answer
        if answer == "slow":
            await asyncio.sleep(30)
        return bool(answer)

    monkeypatch.setattr(partner_modules, "_account_missing", _missing)
    return state


@pytest.mark.asyncio
async def test_the_line_names_the_module_that_refuses_and_no_person(accounts: dict[str, Any]) -> None:
    with partner_task_scope():
        line = await partner_modules.partner_modules_line(BINDINGS, str(USER))
    assert "OpenAEV" in line and "OpenCTI" not in line
    assert str(USER) not in line and "@" not in line
    assert "sign in to or" in line and "Sign in" not in line
    # Only the modules are asked, never another integration.
    assert {module for module, _user in accounts["asked"]} == {"opencti", "openaev"}


@pytest.mark.asyncio
async def test_a_task_with_every_account_carries_nothing(accounts: dict[str, Any]) -> None:
    accounts["openaev"] = False
    with partner_task_scope():
        assert await partner_modules.partner_modules_line(BINDINGS, str(USER)) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [RuntimeError("502 Bad Gateway"), "slow"])
async def test_a_module_that_does_not_answer_adds_nothing_and_never_fails_the_task(
    accounts: dict[str, Any], monkeypatch: pytest.MonkeyPatch, answer: object
) -> None:
    monkeypatch.setattr(partner_modules, "PROBE_BUDGET_SECONDS", 0.05)
    accounts["openaev"] = answer
    with partner_task_scope():
        assert await partner_modules.partner_modules_line(BINDINGS, str(USER)) == ""


@pytest.mark.asyncio
async def test_a_turn_that_answers_no_partner_asks_nothing(accounts: dict[str, Any]) -> None:
    assert await partner_modules.partner_modules_line(BINDINGS, str(USER)) == ""
    assert accounts["asked"] == []


@pytest.mark.asyncio
async def test_no_user_no_module_or_two_platforms_of_one_module_say_nothing(accounts: dict[str, Any]) -> None:
    assert await partner_modules.modules_without_account(BINDINGS, "anonymous") == []
    assert await partner_modules.modules_without_account({"github": str(OPENCTI)}, USER) == []
    two = {"openaev": str(OPENAEV), "openaev#2": str(OPENCTI)}
    assert await partner_modules.modules_without_account(two, USER) == []
    assert accounts["asked"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("auth_type", "state", "missing"),
    [("platform_managed", "missing", True), ("platform_managed", "unknown", False), ("api_key", "missing", False)],
)
async def test_only_a_connection_that_acts_as_the_person_is_asked(
    monkeypatch: pytest.MonkeyPatch, auth_type: str, state: str, missing: bool
) -> None:
    async def _states(modules: list[str], _user: str, _resolver: object) -> dict[str, str]:
        return dict.fromkeys(modules, state)

    monkeypatch.setattr("app.core.database.async_session", lambda: Ctx(FakeDb(auth_type)))
    monkeypatch.setattr(pf, "read_states", _states)
    assert await partner_modules._account_missing("openaev", OPENAEV, str(USER)) is missing


@pytest.mark.asyncio
async def test_the_probe_reads_the_integration_the_run_uses(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[dict[str, Any]] = []

    async def _creds(_db: Any, _user: str, module: str, **kwargs: Any) -> tuple[str, dict[str, str]] | None:
        asked.append(kwargs)
        return (f"https://{module}.example", {"Authorization": "Bearer tok"}) if module == "openaev" else None

    monkeypatch.setattr("app.services.ctem.core.product_credentials.user_creds", _creds)
    db: Any = object()
    held = pf.credential_resolver(db, str(USER), integration_id=OPENAEV)
    assert await held("openaev") == ("https://openaev.example", "https://openaev.example", "tok")
    assert await pf.credential_resolver(db, str(USER))("opencti") is None
    assert asked == [{"integration_id": OPENAEV}, {}]


@pytest.mark.parametrize("anchor", ["run_agent_chat", "assignment"])
def test_every_hop_reads_the_line_before_its_first_model_call(anchor: str) -> None:
    """A consult, a transfer and a background task run ``run_agent_chat``; an assignment has its own prompt."""
    from app.services import assignment_engine
    from app.services.agent_chat import run_agent_chat

    source = inspect.getsource(run_agent_chat if anchor == "run_agent_chat" else assignment_engine)
    assert "partner_modules_line(effective_bindings, " in source


def test_a_refusal_never_asks_the_partner_to_sign_in() -> None:
    verdict = pf.decide((("openaev",),), {"openaev": "missing"})
    assert "Sign in to OpenAEV" in verdict.summary
    with partner_task_scope():
        for text in (verdict.summary, pf.refusal_answer("openaev")):
            assert "OpenAEV" in text and pf.NO_MODULE_ACCOUNT in text
            assert "sign in" not in text.lower() and "member" not in text


# --- One identity per run, whatever an administrator chooses meanwhile ------


def test_a_run_keeps_the_identity_it_was_created_with() -> None:
    chosen, created = uuid.uuid4(), uuid.uuid4()
    live: Any = exposure(run_as_user_id=chosen)
    assert task_svc._executing_user_id(live, run(user_id=created)) == str(created)
    assert task_svc._executing_user_id(live, run()) == str(chosen)


@pytest.mark.asyncio
async def test_a_queued_run_executes_as_the_user_it_was_created_for(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = drive_executor(monkeypatch)
    captured["_run"].user_id = uuid.uuid4()
    await task_svc.execute_task_run(uuid.uuid4())
    assert captured["chat_kwargs"]["user_id"] == str(captured["_run"].user_id)


@pytest.mark.asyncio
async def test_the_answer_to_a_waiting_task_runs_as_the_identity_in_force(monkeypatch: pytest.MonkeyPatch) -> None:
    own_dedup_claims(monkeypatch)
    asked = run(status="completed", user_id=uuid.uuid4())
    live: Any = exposure()
    continued = await task_svc.answer_question(
        FakeDb(asked),
        task=task(asked.id, caller_question="Which tenant?"),
        exposure=live,
        agent=agent(),
        client_id="partner-1",
        provider="oauth_a2a",
        message_id="m-7507",
        parts=[{"text": "acme"}],
    )
    assert continued.user_id == live.run_as_user_id != asked.user_id
    # All it receives of the earlier run is what the caller sent and read.
    assert continued.trigger_payload["a2a_question"] == "Which tenant?"
    assert "messages" not in continued.trigger_payload


@pytest.mark.asyncio
async def test_a_task_never_borrows_the_runs_of_a_user_chosen_since(monkeypatch: pytest.MonkeyPatch) -> None:
    started, chosen = uuid.uuid4(), uuid.uuid4()
    monkeypatch.setattr("app.core.database.async_session", lambda: Ctx(FakeDb(chosen)))
    before = PartnerPrincipal(exposure_id=uuid.uuid4(), client_id="p", run_as_user_id=started)
    after = PartnerPrincipal(exposure_id=uuid.uuid4(), client_id="p", run_as_user_id=chosen)
    assert await partner_owner_reads.partner_owner_id(before) is None
    assert await partner_owner_reads.partner_owner_id(after) == chosen


def test_the_identity_rides_in_the_queued_payload() -> None:
    partner = PartnerPrincipal(exposure_id=uuid.uuid4(), client_id="p", run_as_user_id=USER)
    queued = {PARTNER_PRINCIPAL_PAYLOAD_KEY: partner.as_payload(), PARTNER_TASK_PAYLOAD_KEY: True}
    assert queued_partner_principal(queued) == partner


# --- Which modules stand in the way of a choice ------------------------------


@pytest.fixture
def modules(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    state: dict[str, list[str]] = {"connected": ["opencti", "openaev", "opencrq"], "missing": []}

    async def _connected(_db: Any) -> set[str]:
        return set(state["connected"])

    async def _missing(_db: Any, _user: uuid.UUID, providers: list[str]) -> list[str]:
        return [p for p in providers if p in state["missing"]]

    monkeypatch.setattr("app.services.integration_state.connected_modules", _connected)
    monkeypatch.setattr("app.services.fleet_run_as.missing_providers", _missing)
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("missing", "blocking"),
    [
        ([], ()),
        # The agent works without one of its modules: named, never blocking.
        (["openaev"], ()),
        (["opencti", "openaev"], ("opencti", "openaev")),
    ],
)
async def test_a_module_the_agent_can_work_without_never_blocks(
    modules: dict[str, list[str]], missing: list[str], blocking: tuple[str, ...]
) -> None:
    modules["missing"] = missing
    carrier = SimpleNamespace(slug="x", integration_template_bindings=["opencti", "openaev", "github"])
    check = await run_as.check_modules(FakeDb(), carrier, USER)
    assert set(check.not_connected) == set(missing)
    assert set(check.blocking) == set(blocking)


@pytest.mark.asyncio
async def test_the_module_an_agent_is_about_blocks(
    modules: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "app.agents.builtin_agents.FLEET_REQUIRED_MODULES", {("tester", "one"): ("openaev",), ("other", "two"): ()}
    )
    modules["missing"] = ["openaev"]
    carrier = SimpleNamespace(slug="tester", integration_template_bindings=["opencti", "openaev"])
    assert (await run_as.check_modules(FakeDb(), carrier, USER)).blocking == ("openaev",)
    # A module nobody connected here is absent, and never asked for.
    modules["connected"] = ["opencti"]
    assert (await run_as.check_modules(FakeDb(), carrier, USER)).blocking == ()


def test_no_agent_tool_chooses_the_identity() -> None:
    from pathlib import Path

    import app

    root = Path(app.__file__).parent
    callers = {
        str(path.relative_to(root)) for path in root.rglob("*.py") if "choose_run_as(" in path.read_text("utf-8")
    }
    assert callers == {"a2a/run_as.py", "api/v1/a2a_admin.py"}
