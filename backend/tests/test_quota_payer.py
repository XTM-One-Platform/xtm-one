# SPDX-License-Identifier: Apache-2.0
"""Who starts a run pays its agentic quota, the agent's owner when nobody does (#7490)."""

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
from app.services.run_origin import (
    NOBODY,
    QUOTA_ORIGIN_KEY,
    RunOrigin,
    bind_payer,
    current_origin,
    cut_origin_record,
    origin_record,
    origin_scoped,
    queued_origin,
    started_by_nobody,
    with_origin,
    with_origin_record,
)

OWNER = uuid.uuid4()
USER = uuid.uuid4()
DB: Any = SimpleNamespace()
APP = Path(__file__).resolve().parents[1] / "app"


def _agent(owner: Any = OWNER, company: bool = False, builtin: bool = False) -> SimpleNamespace:
    return SimpleNamespace(user_id=owner, is_company_managed=company, is_builtin=builtin)


@pytest.mark.parametrize("company", [False, True], ids=["shared", "company-managed"])
async def test_a_run_a_person_starts_is_charged_to_them_and_one_nobody_starts_to_the_owner(company: bool) -> None:
    agent = _agent(company=company)
    assert await quota_payer(DB, agent, USER) == USER
    # A scheduled run acts as somebody too: how it was started decides.
    with started_by_nobody():
        assert await quota_payer(DB, agent, USER) == OWNER
        assert await quota_payer(DB, agent, str(USER)) == str(OWNER)
    assert await quota_payer(DB, agent, USER) == USER


async def test_own_agent_charges_its_owner_unchanged() -> None:
    assert await quota_payer(DB, _agent(), OWNER) is OWNER
    with started_by_nobody():
        assert await quota_payer(DB, _agent(), OWNER) is OWNER


async def test_a_call_with_no_account_is_charged_to_the_owner() -> None:
    assert await quota_payer(DB, _agent(), None) == OWNER
    assert await quota_payer(DB, _agent(), "anonymous") == str(OWNER)
    assert await quota_payer(DB, _agent(company=True), "mcp-global") == str(OWNER)


@pytest.mark.parametrize("acting", [USER, str(USER), None, "anonymous"], ids=["uuid", "text", "none", "anonymous"])
async def test_a_built_in_agent_never_charges_the_seed_administrator(acting: Any) -> None:
    assert await quota_payer(DB, _agent(builtin=True, company=True), acting) == acting
    with started_by_nobody():
        assert await quota_payer(DB, _agent(builtin=True, company=True), acting) == acting


async def test_agent_without_owner_or_missing_agent() -> None:
    with started_by_nobody():
        assert await quota_payer(DB, _agent(owner=None), USER) == USER
        assert await quota_payer(DB, None, USER) == USER


async def test_what_a_request_reaches_has_the_payer_of_the_request() -> None:
    """A consult, a transfer or a delegated task of another person's agent follows the request."""
    other = _agent(owner=uuid.uuid4())

    @origin_scoped
    async def turn(acting: Any, agent: Any) -> tuple[Any, dict[str, str]]:
        bind_payer(await quota_payer(DB, agent, acting))
        return await quota_payer(DB, other, acting), origin_record(acting)

    assert await turn(USER, _agent()) == (USER, {QUOTA_ORIGIN_KEY: str(USER)})
    with started_by_nobody():
        assert await turn(USER, _agent()) == (OWNER, {QUOTA_ORIGIN_KEY: str(OWNER)})
    # The payer a turn settled never reaches the next one.
    assert current_origin() is None
    assert await turn(USER, _agent()) == (USER, {QUOTA_ORIGIN_KEY: str(USER)})


def test_queued_work_carries_who_started_it() -> None:
    assert with_origin_record({"type": "manual"}, USER) == {"type": "manual", QUOTA_ORIGIN_KEY: str(USER)}
    assert with_origin_record(None, None) is None
    # Nobody started it: a record the context already held is not believed.
    assert with_origin_record({"type": "webhook", QUOTA_ORIGIN_KEY: str(USER)}, None) == {"type": "webhook"}
    with started_by_nobody():
        assert with_origin_record({}, USER) == {}
    with with_origin(RunOrigin(str(OWNER))):
        assert with_origin_record({}, USER) == {QUOTA_ORIGIN_KEY: str(OWNER)}
    assert queued_origin({QUOTA_ORIGIN_KEY: str(USER)}) == RunOrigin(str(USER))
    # Queued by the previous release, or by nobody: the owner pays.
    for record in (None, {}, {"type": "manual"}, {QUOTA_ORIGIN_KEY: "anonymous"}, {QUOTA_ORIGIN_KEY: 7}):
        assert queued_origin(record) == NOBODY


def test_a_chained_run_counts_for_who_started_the_first_one() -> None:
    from types import SimpleNamespace

    from app.services.assignment_engine import _quota_starter

    by_hand: Any = SimpleNamespace(trigger_context={"type": "manual", QUOTA_ORIGIN_KEY: str(USER)})
    scheduled: Any = SimpleNamespace(trigger_context={"type": "schedule"})
    assert _quota_starter({"type": "chain"}, None, by_hand) == str(USER)
    assert _quota_starter({"type": "chain"}, None, scheduled) is None
    # A follow-up counts for the person who asks it, a fan-out for none of the people it runs for.
    assert _quota_starter({"type": "followup"}, OWNER, by_hand) == OWNER
    assert _quota_starter({"type": "schedule_fanout"}, USER, None) is None


def test_a_cut_turn_resumes_with_the_payer_it_had() -> None:
    import json

    from app.services.cut_turn_resume import CutTurn

    def resumed(origin: RunOrigin | None) -> Any:
        with with_origin(origin):
            cut = CutTurn("c", str(USER), None, None, "deploy", 0, "", quota_origin=cut_origin_record())
        read = CutTurn.from_raw(cut.to_json())
        assert read is not None
        return None if read.quota_origin is None else queued_origin(read.quota_origin)

    for origin in (None, NOBODY, RunOrigin(str(OWNER))):
        assert resumed(origin) == origin
    earlier = CutTurn.from_raw(json.dumps({"conversation_id": "c", "user_id": str(USER)}))
    assert earlier is not None and earlier.quota_origin is None


async def test_an_event_listener_is_started_by_nobody() -> None:
    from app.services.event_bus import _listener_context

    assert _listener_context().run(current_origin) == NOBODY


@pytest.mark.parametrize(
    ("channel", "verified", "identified"),
    [("slack", True, True), ("google_chat", False, False), ("whatsapp", False, False), ("web", False, True)],
)
async def test_a_sender_the_channel_did_not_verify_never_spends_the_account_they_name(
    channel: str, verified: bool, identified: bool
) -> None:
    from app.channels.base import ChannelType, InboundMessage
    from app.channels.router import _origin_of_sender

    @_origin_of_sender
    async def handle(_inbound: InboundMessage) -> Any:
        return await quota_payer(DB, _agent(), USER)

    inbound = InboundMessage(channel=ChannelType(channel), text="hello", sender_verified=verified)
    assert await handle(inbound) == (USER if identified else OWNER)


def test_a_queued_channel_message_keeps_whether_its_sender_was_verified() -> None:
    import json

    from app.channels.base import ChannelType, InboundMessage
    from app.services.channel_continuation import _inbound_from_queue, _queue_item

    def item(verified: bool) -> dict[str, Any]:
        queued: dict[str, Any] = json.loads(
            _queue_item(InboundMessage(channel=ChannelType.TEAMS, text="a", sender_verified=verified))
        )
        return queued

    assert _inbound_from_queue([item(True), item(True)]).sender_verified is True
    assert _inbound_from_queue([item(True), item(False)]).sender_verified is False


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
