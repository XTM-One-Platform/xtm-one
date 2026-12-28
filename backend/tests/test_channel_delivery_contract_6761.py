"""What each channel answers a run notice, a work item's notify ask, a decision surface and a flow step (#6761).

The exact values stored, refused and shown, whichever module holds them.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.channels.profile import channel_profiles
from app.core.config import settings
from app.services import decision_answer_links, decision_router, notify, work_item_notify
from app.services.flow_catalog import NODE_KINDS

INTEGRATION_MISSING = "payload.notify.integration must name the Microsoft integration that sends it"


def test_the_decision_surfaces_are_the_stored_ones() -> None:
    links = {"teams_chat", "teams_channel", "google_chat", "email"}
    surfaces = {
        *("router", "web", "inbox", "bell", "push", "mail"),
        *("teams_card", "slack_card", "whatsapp_card", "google_chat_card"),
        *links,
        *("delegate", "chat"),
    }
    assert links == decision_answer_links.LINK_SURFACES
    assert surfaces == decision_router.SURFACES


def _send_message_node() -> Any:
    return next(kind for kind in NODE_KINDS if kind.kind == "action.send_message")


def test_the_send_message_step_offers_the_channels_in_their_order() -> None:
    channel = next(field for field in _send_message_node().config_fields if field.name == "channel")
    assert list(channel.options) == [
        {"value": "slack", "label": "Slack"},
        {"value": "teams", "label": "Microsoft Teams"},
        {"value": "discord", "label": "Discord"},
        {"value": "telegram", "label": "Telegram"},
        {"value": "whatsapp", "label": "WhatsApp"},
        {"value": "google_chat", "label": "Google Chat"},
        {"value": "email", "label": "Email"},
    ]


def test_a_flow_step_posts_to_slack_and_teams_only() -> None:
    assert {channel for channel, profile in channel_profiles().items() if profile.flow_delivery} == {"slack", "teams"}


# --- the notify ask of a work item ------------------------------------------------


@pytest.mark.parametrize(
    ("spec", "stored", "label", "key"),
    [
        (
            {"user": " a@b.c ", "integration": "x"},
            {"channel": "teams_dm", "user": "a@b.c", "integration": "x"},
            "a@b.c",
            "a@b.c",
        ),
        (
            {"channel": "Teams", "chat_id": "19:C", "integration": "x"},
            {"channel": "teams_dm", "chat_id": "19:C", "integration": "x"},
            "a Teams chat",
            "19:c",
        ),
        (
            {"channel": "teams_dm", "chat_id": "48:notes", "integration": "x"},
            {"channel": "teams_dm", "chat_id": "48:notes", "integration": "x"},
            "the account's own Teams chat",
            "48:notes",
        ),
        (
            {"team_id": "T", "channel_id": "C", "integration": "x"},
            {"channel": "teams_channel", "team_id": "T", "channel_id": "C", "integration": "x"},
            "a Teams channel",
            "t/c",
        ),
        (
            {"channel": "email", "user": "A@b.c", "integration": "x"},
            {"channel": "email", "user": "A@b.c", "integration": "x"},
            "the email address A@b.c",
            "a@b.c",
        ),
        (
            {"channel": "google_chat", "space": "spaces/AAA1"},
            {"channel": "google_chat", "space": "spaces/AAA1"},
            "the Google Chat space spaces/AAA1",
            "spaces/aaa1",
        ),
        (
            {"channel": "google_chat", "user": "a@b.c", "integration": "g"},
            {"channel": "google_chat", "user": "a@b.c", "integration": "g"},
            "a@b.c on Google Chat",
            "a@b.c",
        ),
    ],
)
def test_an_ask_is_stored_named_and_keyed_as_its_channel_says(
    monkeypatch: pytest.MonkeyPatch, spec: dict[str, str], stored: dict[str, str], label: str, key: str
) -> None:
    assert work_item_notify.normalize_notify_payload({"notify": spec}) == {"notify": stored}
    assert work_item_notify.target_label(stored) == label
    # The key is what the list of test recipients holds.
    monkeypatch.setattr(settings, "work_item_notify_test_recipients", key)
    work_item_notify.refuse_test_recipient({"notify": stored}, correlation_key="test:x", title=None)
    if key != work_item_notify.SELF_CHAT_ID:
        monkeypatch.setattr(settings, "work_item_notify_test_recipients", "other")
        with pytest.raises(work_item_notify.NotifyError, match="a test work item"):
            work_item_notify.refuse_test_recipient({"notify": stored}, correlation_key="test:x", title=None)


_CHAT_AND_USER = "payload.notify names either user (a person's email) or chat_id (an existing Teams chat), not both"
_CHANNEL_IDS = (
    "payload.notify with channel teams_channel needs team_id and channel_id "
    "(list_microsoft_teams_and_channels gives them)"
)


@pytest.mark.parametrize(
    ("spec", "refusal"),
    [
        (
            {"channel": "Slack", "user": "a@b.c"},
            "payload.notify.channel 'slack' is not supported (supported: teams_dm, teams_channel, email, google_chat)",
        ),
        ({"user": "a@b.c"}, INTEGRATION_MISSING),
        ({"channel": "email", "user": "a@b.c"}, INTEGRATION_MISSING),
        ({"team_id": "t", "channel_id": "c"}, INTEGRATION_MISSING),
        ({"user": "a@b.c", "chat_id": "19:c"}, _CHAT_AND_USER),
        (
            {"chat_id": "a/b"},
            "payload.notify.chat_id is not a Teams chat id (list_microsoft_chats gives them; 48:notes is the sending "
            "account's own chat)",
        ),
        ({"team_id": "t"}, _CHANNEL_IDS),
        ({"channel": "teams_channel", "team_id": "..", "channel_id": "c"}, _CHANNEL_IDS),
        (
            {"channel": "email", "user": "a@b.c, d@e.f"},
            "payload.notify with channel email needs user, one email address",
        ),
        (
            {"channel": "google_chat", "space": "spaces/A", "user": "a@b.c"},
            "payload.notify with channel google_chat names either space or user, not both",
        ),
        (
            {"channel": "google_chat"},
            "payload.notify with channel google_chat needs space (spaces/ followed by the space id) or user, one "
            "email address",
        ),
    ],
)
def test_an_ask_that_cannot_be_sent_is_refused_in_its_channels_words(spec: dict[str, str], refusal: str) -> None:
    with pytest.raises(work_item_notify.NotifyError) as refused:
        work_item_notify.normalize_notify_payload({"notify": spec})
    assert str(refused.value) == refusal


@pytest.mark.parametrize(
    ("integration", "provider", "sentences"),
    [
        (
            "microsoft",
            "microsoft",
            {
                "create_microsoft_chat": "Initial message sent.",
                "send_microsoft_email": "Email sent to ",
                "send_microsoft_chat_message": "Chat message sent.",
                "send_microsoft_channel_message": "Message sent to channel.",
                "update_microsoft_chat_message": "Chat message updated.",
                "update_microsoft_channel_message": "Channel message updated.",
            },
        ),
        ("google", "google", {"send_google_chat_message": "Message sent to "}),
    ],
)
def test_an_agent_sends_through_the_provider_of_the_channel(
    monkeypatch: pytest.MonkeyPatch, integration: str, provider: str, sentences: dict[str, str]
) -> None:
    from app.channels import microsoft_notify
    from app.services import google_chat_decision_cards

    asked: list[tuple[Any, ...]] = []
    monkeypatch.setattr(work_item_notify, "agent_tool_caller", lambda *args: asked.append(args))
    monkeypatch.setattr(microsoft_notify, "agent_tool_caller", lambda *args: asked.append(args))
    caller = {
        "microsoft": microsoft_notify.agent_graph_caller,
        "google": google_chat_decision_cards.agent_chat_caller,
    }[integration]
    caller("item", "ref")
    assert asked == [("item", "ref", provider, sentences)]


# --- the result of a run ------------------------------------------------------------


def _delivery(monkeypatch: pytest.MonkeyPatch, *, company: bool = False) -> tuple[AsyncMock, Any, Any]:
    web = AsyncMock()
    monkeypatch.setattr(notify, "_notify_web", web)
    monkeypatch.setattr(notify, "_persist_notification_activity", AsyncMock())
    owner = SimpleNamespace(email="a@b.c", channel_identities={}, language="en")
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: owner)))
    run = SimpleNamespace(
        id=uuid.uuid4(),
        user_id="u1",
        status="completed",
        result_summary="Done.",
        error=None,
        is_company_managed=company,
    )
    return web, db, run


@pytest.mark.parametrize(
    ("notify_via", "title", "message"),
    [
        ("teams", "Teams notification", "Teams bot not configured \u2014 Done."),
        ("slack", "Slack notification", "Slack bot not configured \u2014 Done."),
        ("whatsapp", "WhatsApp notification", "WhatsApp bot not configured \u2014 Done."),
        ("google_chat", "Google Chat notification", "Done."),
        ("email", "Email notification", "Done."),
        ("web", "Digest", "Done."),
        # No run is sent to these yet, and an unknown name is no channel: the web, as by default.
        ("discord", "Digest", "Done."),
        ("telegram", "Digest", "Done."),
        ("pigeon", "Digest", "Done."),
    ],
)
async def test_a_channel_that_cannot_send_tells_the_owner_on_the_web(
    monkeypatch: pytest.MonkeyPatch, notify_via: str, title: str, message: str
) -> None:
    web, db, run = _delivery(monkeypatch)
    monkeypatch.setattr("app.channels.teams._get_teams_creds", AsyncMock(return_value=None))
    monkeypatch.setattr("app.channels.google_chat._get_googlechat_creds", AsyncMock(return_value=None))
    monkeypatch.setattr("app.channels.base.get_channel_bot", AsyncMock(return_value=None))
    assignment: Any = SimpleNamespace(id=uuid.uuid4(), name="Digest", trigger_config={"notify_via": notify_via})
    agent: Any = SimpleNamespace(name="Scout")
    await notify.deliver_notification(db, run, assignment, agent)
    web.assert_awaited_once_with("u1", "Scout", title, message, is_company=False)


@pytest.mark.parametrize("notify_via", ["web", "discord", "pigeon"])
async def test_a_company_run_is_broadcast_once_when_no_channel_sends_it(
    monkeypatch: pytest.MonkeyPatch, notify_via: str
) -> None:
    web, db, run = _delivery(monkeypatch, company=True)
    assignment: Any = SimpleNamespace(id=uuid.uuid4(), name="Digest", trigger_config={"notify_via": notify_via})
    agent: Any = SimpleNamespace(name="Scout")
    await notify.deliver_notification(db, run, assignment, agent)
    web.assert_awaited_once_with("u1", "Scout", "Digest", "Done.", is_company=True)


def test_a_result_is_shown_under_its_agents_name() -> None:
    agent: Any = SimpleNamespace(name="Scout")
    assert notify.run_text(agent, "Done.", "en") == "**Scout**\n\nDone."
    assert notify.run_text(agent, "Done.", "en", bold="*") == "*Scout*\n\nDone."
    assert notify.run_text(agent, "Assignment 'Digest' failed.", "fr") != "**Scout**\n\nAssignment 'Digest' failed."
