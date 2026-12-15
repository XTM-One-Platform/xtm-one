"""An owner instructing the agent from their own messages while it only listens otherwise (#4537)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from app.services.agent_accounts import instructions, pipeline
from app.services.agent_accounts.conversation import (account_brief,
                                                      message_context)
from app.services.agent_accounts.events import AccountEvent
from app.services.agent_accounts.providers import get_provider
from app.services.agent_accounts.rules import (REASONS, AccountSettings,
                                               EventState, RuleError,
                                               carries_marker, evaluate,
                                               follows_channel_threads,
                                               hears_channel_in_full,
                                               listening_plan, normalize_rule,
                                               normalize_rules, reply_color)
from app.services.teams_format import TEAMS_TEXT_COLORS, color_teams_html

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)  # a Tuesday
TEAMS = get_provider("microsoft_teams").capabilities


def _event(**overrides) -> AccountEvent:
    values = {
        "provider": "microsoft_teams",
        "conversation_type": "group",
        "conversation_id": "chat-1",
        "thread_id": "chat-1",
        "message_id": "m1",
        "sender_id": "alice-id",
        "sender_name": "Alice",
        "text": "Can you send me the figures?",
        "created_at": NOW,
    }
    values.update(overrides)
    return AccountEvent(**values)


def _instruction(**overrides) -> AccountEvent:
    values = {
        "message_id": "m2",
        "sender_id": "owner-id",
        "sender_name": "Olivia",
        "text": "@me draft a reply to this and put the figures in a table",
        "from_account": True,
    }
    values.update(overrides)
    return _event(**values)


def _rule(**overrides) -> dict:
    return {"id": "listen", "name": "Listen", "trigger": "owner_instruction", **overrides}


def _settings(*rules: dict, **overrides) -> AccountSettings:
    values = {
        "mode": "on_behalf",
        "response_mode": "approval",
        "ai_label_enabled": True,
        "grace_period_seconds": 120,
        "owner_takeover_minutes": 60,
        "max_replies_per_hour": 10,
        "rules": normalize_rules(list(rules or [_rule()]), capabilities=TEAMS),
    }
    values.update(overrides)
    return AccountSettings(**values)


# -- the rule ----------------------------------------------------------------


def test_the_rule_stores_its_marker_at_me_by_default():
    assert normalize_rule(_rule())["owner_instruction_marker"] == "@me"
    assert normalize_rule(_rule(owner_instruction_marker=" !agent "))["owner_instruction_marker"] == "!agent"
    for bad in ("@ me", "x" * 41, 3):
        with pytest.raises(RuleError):
            normalize_rule(_rule(owner_instruction_marker=bad))


@pytest.mark.parametrize(
    ("text", "carries"),
    [
        ("@me draft a reply", True),
        ("sum it up @ME.", True),
        ("ok\u00a0@me, answer here", True),
        ("olivia@me.com", False),
        ("@meeting tomorrow", False),
        ("see @me.com", False),
        ("no marker", False),
    ],
)
def test_the_marker_is_a_word_of_its_own(text, carries):
    assert carries_marker(text, "@me") is carries


def test_a_rules_own_marker_replaces_at_me():
    settings = _settings(_rule(owner_instruction_marker="!agent"))
    assert evaluate(settings, _instruction(text="!agent sum it up"), EventState(now=NOW)).owner_instruction
    assert evaluate(settings, _instruction(), EventState(now=NOW)).reason == "own_message"


def test_a_mention_alone_is_no_instruction():
    """Microsoft Teams refuses a mention of oneself: only the marker counts."""
    event = _instruction(text="Olivia draft a reply", mentions_account=True)
    assert evaluate(_settings(), event, EventState(now=NOW)).reason == "own_message"


def test_the_rule_stores_where_the_result_goes_the_agent_by_default():
    assert normalize_rule(_rule())["owner_instruction_destination"] == "agent"
    assert normalize_rule(_rule(owner_instruction_destination="owner"))["owner_instruction_destination"] == "owner"
    with pytest.raises(RuleError):
        normalize_rule(_rule(owner_instruction_destination="everyone"))


def test_a_platform_that_cannot_hear_its_owners_instructions_refuses_the_trigger():
    normalize_rule(_rule(), capabilities=TEAMS)
    for key in ("microsoft_outlook", "google_gmail", "whatsapp"):
        with pytest.raises(RuleError, match="cannot instruct"):
            normalize_rule(_rule(), capabilities=get_provider(key).capabilities)


def test_the_new_reason_is_a_reason():
    assert "awaiting_owner_instruction" in REASONS


# -- the decision ------------------------------------------------------------


def test_the_owners_marker_is_an_instruction():
    decision = evaluate(_settings(), _instruction(), EventState(now=NOW))
    assert decision.respond and decision.reason == "respond"
    assert decision.owner_instruction and decision.destination == "agent"
    assert decision.must_reply and decision.grace_period_seconds == 0
    assert decision.response_mode == "approval" and decision.ai_label
    assert decision.as_dict()["owner_instruction"] is True


def test_the_rule_can_force_the_destination():
    settings = _settings(_rule(owner_instruction_destination="conversation", response_mode="auto"))
    decision = evaluate(settings, _instruction(), EventState(now=NOW))
    assert decision.destination == "conversation" and decision.response_mode == "auto"


@pytest.mark.parametrize(
    "event",
    [
        pytest.param(_instruction(text="draft a reply to this"), id="no-marker"),
        pytest.param(_instruction(text="write to olivia@me.com"), id="marker-inside-an-address"),
        pytest.param(_instruction(from_agent_account=True), id="another-agent-account"),
        pytest.param(_instruction(text="  "), id="empty"),
    ],
)
def test_an_own_message_that_is_not_an_instruction_stays_the_accounts(event):
    decision = evaluate(_settings(), event, EventState(now=NOW))
    assert not decision.respond and decision.reason == "own_message" and not decision.owner_instruction


def test_the_agents_own_post_is_never_an_instruction():
    decision = evaluate(_settings(), _instruction(), EventState(now=NOW, agent_post=True))
    assert decision.reason == "own_message"


def test_an_instruction_outside_the_rules_conversations_is_the_owner_writing():
    settings = _settings(_rule(conversations=[{"id": "chat-2", "type": "group"}]))
    assert evaluate(settings, _instruction(), EventState(now=NOW)).reason == "own_message"
    # A mention rule never reads the account's own message.
    settings = _settings({"id": "m", "trigger": "mention"})
    assert evaluate(settings, _instruction(), EventState(now=NOW)).reason == "own_message"


def test_the_owner_asking_is_held_by_neither_the_takeover_nor_the_active_hours():
    settings = _settings(
        active_hours={"timezone": "UTC", "mode": "inside", "windows": [{"days": [6], "start": "09:00", "end": "10:00"}]}
    )
    decision = evaluate(settings, _instruction(), EventState(now=NOW, owner_active=True, replies_last_hour=99))
    assert decision.respond


def test_the_accounts_turns_per_hour_hold_an_instruction():
    settings = _settings(max_turns_per_hour=2)
    decision = evaluate(settings, _instruction(), EventState(now=NOW, turns_last_hour=2))
    assert not decision.respond and decision.reason == "account_rate_limited" and decision.owner_instruction


def test_an_ignore_rule_of_instructions_ignores_them():
    settings = _settings(_rule(action="ignore"))
    assert evaluate(settings, _instruction(), EventState(now=NOW)).reason == "ignored_by_rule"


@pytest.mark.parametrize("conversation_type", ["direct", "group", "channel"])
def test_everyone_else_is_heard_never_answered(conversation_type):
    event = _event(conversation_type=conversation_type, mentions_account=True)
    decision = evaluate(_settings(), event, EventState(now=NOW, thread_active=True))
    assert not decision.respond and decision.reason == "awaiting_owner_instruction"


def test_a_rule_after_it_still_answers_the_people_it_names():
    settings = _settings(_rule(), {"id": "boss", "trigger": "any", "senders": [{"id": "boss-id"}]})
    assert evaluate(settings, _event(sender_id="boss-id"), EventState(now=NOW)).respond
    assert evaluate(settings, _event(), EventState(now=NOW)).reason == "awaiting_owner_instruction"


# -- listening ---------------------------------------------------------------


def test_an_instruction_rule_subscribes_to_no_channel():
    """Its plain-text marker is never a mention: a channel's mentions never bring it."""
    plan = listening_plan(_settings(_rule(conversation_types=["channel"])))
    assert plan.empty
    named = _settings(_rule(conversations=[{"id": "c1", "type": "channel", "team_id": "t1"}]))
    assert listening_plan(named).channels == ()
    assert listening_plan(_settings(_rule())).chats


def test_a_channel_another_rule_hears_in_full_brings_the_instruction():
    named = [{"id": "c1", "type": "channel", "team_id": "t1"}]
    settings = _settings(_rule(), {"id": "all", "trigger": "any", "conversations": named})
    plan = listening_plan(settings)
    assert hears_channel_in_full(plan, "c1")
    event = _instruction(conversation_type="channel", conversation_id="c1", thread_id="root")
    assert evaluate(settings, event, EventState(now=NOW)).owner_instruction


def test_an_instruction_rule_follows_no_thread():
    settings = _settings(_rule(conversation_types=["channel"], continue_threads=True))
    assert not follows_channel_threads(settings, "channel-1")


# -- the turn's structure ------------------------------------------------------


def test_the_agent_says_where_the_result_goes():
    schema = instructions.output_schema()
    assert schema["properties"]["destination"]["enum"] == ["owner", "conversation"]
    text = json.dumps({"destination": "conversation", "result": "Here are the figures"})
    assert instructions.read(text, "agent") == instructions.Result("conversation", "Here are the figures")
    assert instructions.read(f"```json\n{text}\n```", "agent").destination == "conversation"


@pytest.mark.parametrize(
    "text",
    ["just text", json.dumps({"destination": "everyone", "result": "x"}), json.dumps({"destination": "owner"})],
)
def test_anything_but_the_structure_is_no_result(text):
    assert instructions.read(text, "agent") is None


def test_a_forced_destination_takes_the_text_as_it_is():
    assert instructions.read(" Draft ", "owner") == instructions.Result("owner", "Draft")
    assert instructions.read("", "conversation") is None
    assert not instructions.asks_agent("owner") and instructions.asks_agent("agent")


def test_the_brief_says_whose_instruction_it_is_and_where_its_result_goes():
    common = {
        "mode": "on_behalf",
        "platform_label": "Microsoft Teams",
        "account_name": "Olivia",
        "conversation_name": None,
        "instructions": "",
    }
    private = account_brief(**common, owner_instruction="owner")
    assert "wrote you an instruction" in private and "Olivia alone, never" in private
    assert "answer the last one" not in private
    decided = account_brief(**common, owner_instruction="agent", label="Sent by an AI agent")
    assert "`destination`" in decided and "Sent by an AI agent" in decided
    posted = account_brief(**common, owner_instruction="conversation")
    assert "posted in the conversation" in posted


def test_a_structured_turn_says_its_policy_is_the_schema():
    decision = evaluate(_settings(), _instruction(), EventState(now=NOW))
    context = message_context(_instruction(), decision, platform="teams", brief="", schema=True)
    assert context["response_policy"] == "schema"
    assert message_context(_instruction(), decision, platform="teams", brief="")["response_policy"] == "always"


# -- the color ----------------------------------------------------------------


def test_the_reply_color_says_why_the_agent_wrote():
    assert reply_color("on_behalf", owner_instruction=False) == "blue"
    assert reply_color("on_behalf", owner_instruction=True) == "green"
    assert reply_color("ai_user", owner_instruction=False) is None
    assert {"blue", "green"} <= set(TEAMS_TEXT_COLORS)


def test_every_run_of_text_is_colored_mentions_included():
    html = '<p><at id="0">Bob</at> here are the <strong>figures</strong></p><ul><li>one</li></ul><br/>'
    colored = color_teams_html(html, "green")
    green = TEAMS_TEXT_COLORS["green"]
    assert colored.count(f'<span style="color:{green}">') == 2
    assert (
        f'<p><span style="color:{green}"><at id="0">Bob</at> here are the <strong>figures</strong></span></p>'
        in colored
    )
    assert f'<li><span style="color:{green}">one</span></li>' in colored


def test_a_table_is_colored_cell_by_cell():
    colored = color_teams_html("<table><tr><td>a</td><td></td></tr></table>", "blue")
    assert colored.count("color:") == 1 and "<td></td>" in colored


@pytest.mark.parametrize("color", ["", "purple", "#ff0000"])
def test_a_color_outside_the_palette_changes_nothing(color):
    assert color_teams_html("<p>hi</p>", color) == "<p>hi</p>"


async def test_the_teams_provider_colors_the_reply_it_posts():
    provider = get_provider("microsoft_teams")
    session = SimpleNamespace(text_color="green", account_external_id="me", delivery={})
    body = await provider._reply_body(session, {"kind": "chat", "chat_id": "c"}, "Here **they** are")
    assert f"color:{TEAMS_TEXT_COLORS['green']}" in body["body"]["content"]
    session.text_color = None
    body = await provider._reply_body(session, {"kind": "chat", "chat_id": "c"}, "Here **they** are")
    assert "color:" not in body["body"]["content"]


# -- the pipeline --------------------------------------------------------------


@pytest.fixture
def quiet_state(monkeypatch) -> dict[str, list]:
    calls: dict[str, list] = {"owner_active": [], "first": []}

    async def no(*_args, **_kwargs):
        return False

    async def owner_active(*args, **_kwargs):
        calls["owner_active"].append(args)

    async def first(*args, **_kwargs):
        calls["first"].append(args)
        return True

    async def nothing(*_args, **_kwargs):
        return None

    monkeypatch.setattr(pipeline.state, "was_sent_by_agent", no)
    monkeypatch.setattr(pipeline.state, "is_sending", no)
    monkeypatch.setattr(pipeline.state, "mark_owner_active", owner_active)
    monkeypatch.setattr(pipeline.state, "first_delivery", first)
    monkeypatch.setattr(pipeline, "publish_owner_sent", nothing)
    return calls


def _account(*rules: dict) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(), provider="microsoft_teams", owner_takeover_minutes=60, rules=rules or (_rule(),)
    )


async def test_an_instruction_starts_a_turn_and_is_no_takeover(quiet_state, monkeypatch):
    async def decide(account, event, db=None):
        return evaluate(_settings(), event, EventState(now=NOW))

    monkeypatch.setattr(pipeline, "decide", decide)
    decision = await pipeline._owner_instruction(_account(), _instruction(), db=None)
    assert decision is not None and decision.owner_instruction
    assert quiet_state["owner_active"] == [] and len(quiet_state["first"]) == 1


async def test_the_owner_writing_otherwise_still_takes_over(quiet_state, monkeypatch):
    async def decide(account, event, db=None):
        return evaluate(_settings(), event, EventState(now=NOW))

    monkeypatch.setattr(pipeline, "decide", decide)
    assert await pipeline._owner_instruction(_account(), _instruction(text="thanks all"), db=None) is None
    assert len(quiet_state["owner_active"]) == 1 and quiet_state["first"] == []


async def test_the_agents_echo_is_never_an_instruction(quiet_state, monkeypatch):
    async def yes(*_args, **_kwargs):
        return True

    monkeypatch.setattr(pipeline.state, "was_sent_by_agent", yes)
    assert await pipeline._owner_instruction(_account(), _instruction(), db=None) is None
    assert quiet_state["owner_active"] == []


async def test_a_result_meant_for_the_conversation_past_its_hourly_limit_goes_to_the_owner(monkeypatch):
    async def busy(*_args, **_kwargs):
        return False, False, 10

    monkeypatch.setattr(pipeline.state, "conversation_state", busy)
    account = SimpleNamespace(id=uuid.uuid4(), max_replies_per_hour=10)
    to_owner, note = await pipeline._instruction_destination(
        account, _instruction(), instructions.Result("conversation", "x")
    )
    assert to_owner and "limit" in (note or "")
    assert await pipeline._instruction_destination(account, _instruction(), instructions.Result("owner", "x")) == (
        True,
        None,
    )


def test_an_instruction_reply_is_told_apart_by_its_origin():
    assert pipeline.is_instruction_reply(SimpleNamespace(origin={"owner_instruction": {"destination": "to_owner"}}))
    assert not pipeline.is_instruction_reply(SimpleNamespace(origin=None))


def test_the_owners_notification_opens_the_results_given_to_them():
    from app.services.notification_feed import _agent_account_route

    account_id = str(uuid.uuid4())
    assert (
        _agent_account_route(account_id, "instruction")
        == f"/profile/agent-accounts/{account_id}/replies?status=to_owner"
    )


async def test_an_instruction_run_again_after_a_platform_stop_is_not_a_duplicate(quiet_state, monkeypatch):
    """A cut turn is parked and run again with ``after_grace``: its first delivery was claimed already."""

    async def decide(account, event, db=None):
        return evaluate(_settings(), event, EventState(now=NOW))

    async def already_claimed(*args, **_kwargs):
        quiet_state["first"].append(args)
        return False

    monkeypatch.setattr(pipeline, "decide", decide)
    monkeypatch.setattr(pipeline.state, "first_delivery", already_claimed)
    assert await pipeline._owner_instruction(_account(), _instruction(), db=None) is None
    quiet_state["first"].clear()
    decision = await pipeline._owner_instruction(_account(), _instruction(), db=None, after_grace=True)
    assert decision is not None and decision.owner_instruction
    assert quiet_state["first"] == []


async def test_the_owners_later_messages_never_cancel_a_resumed_instruction(monkeypatch):
    """``owner_replied`` is the owner answering someone themselves; an instruction is the owner asking."""
    decision = evaluate(_settings(), _instruction(), EventState(now=NOW))
    account = SimpleNamespace(id=uuid.uuid4(), provider="microsoft_teams", agent_id=uuid.uuid4(), max_turns_per_hour=0)
    replied: list = []

    async def owner_replied(*args, **_kwargs):
        replied.append(args)
        return True

    async def no_turn(*_args, **_kwargs):
        return False

    recorded: list = []

    async def record(_account_id, _event, _decision, outcome, **_kwargs):
        recorded.append(outcome)

    async def session(*_args, **_kwargs):
        return SimpleNamespace()

    async def agent(*_args, **_kwargs):
        return SimpleNamespace(enabled=True)

    monkeypatch.setattr(pipeline, "_owner_replied_since", owner_replied)
    monkeypatch.setattr(pipeline, "open_session", session)
    monkeypatch.setattr(pipeline.state, "take_turn", no_turn)
    monkeypatch.setattr(pipeline.activity, "record_decision", record)
    db = SimpleNamespace(get=agent)
    await pipeline._answer_turn(
        db, account, _instruction(), decision, after_grace=True, progress=pipeline._AnswerProgress()
    )
    # Past the owner-replied check: the hour's turn was asked for (refused here, so nothing runs).
    assert replied == [] and recorded == ["account_rate_limited"]
