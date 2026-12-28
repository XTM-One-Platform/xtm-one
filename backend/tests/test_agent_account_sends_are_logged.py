"""Every message sent through an agent account's integration is in the account's activity log (#7044).

A guard over every agent account provider, then the send paths that skipped the
log, run for real on an API answered in memory:

* every tool that writes, on every integration an agent account can use, is
  named here as a send or as something else, and every send reaches the log. A
  new tool, or a new provider, fails until it is classified;
* the first message of ``create_microsoft_chat``;
* the Gmail sends, with and without attachments;
* the sends of a WhatsApp linked-device gateway.
"""

from __future__ import annotations

import base64
import types
import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.api.v1.integration_catalog import build_dummy_token
from app.channels import microsoft_notify
from app.integrations.providers import google, whatsapp, whatsapp_gateway
from app.integrations.providers import microsoft as ms
from app.llm.base import FileRef
from app.services import agent_posts
from app.services.agent_accounts import sent_log
from app.services.agent_accounts.providers import providers
from app.services.integration_tools import PROVIDER_TOOLS, BindingBasis, ToolBindings
from app.services.teams_chat_posts import is_agent_teams_chat_post
from app.tools.base import CallableToolExecutor, FileContext, ToolCall, ToolDefinition

pytestmark = pytest.mark.asyncio

INTEGRATION_ID = "11111111-1111-4111-8111-111111111111"
ORIGIN = {"source": "assignment", "run_id": "run-1", "assignment_id": "assignment-1"}
GATEWAY_TOKEN = whatsapp_gateway.gateway_token("whapi", "", "channel-token")

# -- the guard ----------------------------------------------------------------

#: The tools that send a message in the account's name: each calls the log.
SENDS: dict[str, set[str]] = {
    "microsoft": {
        "send_microsoft_chat_message",
        "create_microsoft_chat",
        "send_microsoft_chat_file",
        "send_microsoft_channel_message",
        "reply_microsoft_channel_message",
        "send_microsoft_channel_file",
        "send_microsoft_email",
        "send_microsoft_draft",
        "forward_microsoft_email",
        "reply_microsoft_email_in_thread",
    },
    "google": {"send_gmail", "send_gmail_draft", "reply_gmail"},
    "whatsapp": {
        "send_whatsapp_message",
        "send_whatsapp_template",
        "send_whatsapp_media",
        "send_whatsapp_interactive",
        "send_whatsapp_poll",
    },
}

#: The other tools that write: they send no message an account's log would hold.
#: An edit, a reaction or a removal acts on a message already sent, a draft has
#: not left, an invitation or a share is written by the platform behind it, and
#: Google Chat is no agent account provider.
OTHER_WRITES: dict[str, set[str]] = {
    "microsoft": {
        "add_microsoft_channel_member",
        "add_microsoft_channel_message_reaction",
        "add_microsoft_chat_members",
        "add_microsoft_chat_message_reaction",
        "add_microsoft_document_comments",
        "add_microsoft_team_member",
        "add_microsoft_workbook_table_rows",
        "clear_microsoft_workbook_range",
        "complete_microsoft_task",
        "convert_microsoft_drive_file_to_pdf",
        "create_microsoft_calendar_event",
        "create_microsoft_channel",
        "create_microsoft_draft_email",
        "create_microsoft_draft_reply",
        "create_microsoft_drive_folder",
        "create_microsoft_drive_item_link",
        "create_microsoft_task",
        "delete_microsoft_calendar_event",
        "delete_microsoft_channel_message",
        "delete_microsoft_chat_message",
        "delete_microsoft_document_comments",
        "delete_microsoft_draft",
        "delete_microsoft_drive_file",
        "delete_microsoft_task",
        "flag_microsoft_email",
        "manage_microsoft_workbook_sheet",
        "mark_microsoft_email_read",
        "move_microsoft_drive_file",
        "remove_microsoft_channel_member",
        "remove_microsoft_channel_message_reaction",
        "remove_microsoft_chat_member",
        "remove_microsoft_chat_message_reaction",
        "remove_microsoft_drive_item_permission",
        "remove_microsoft_team_member",
        "rename_microsoft_drive_file",
        "respond_microsoft_calendar_event",
        "share_microsoft_drive_item",
        "unflag_microsoft_email",
        "update_microsoft_calendar_event",
        "update_microsoft_channel_message",
        "update_microsoft_chat",
        "update_microsoft_chat_message",
        "update_microsoft_list_item_fields",
        "update_microsoft_task",
        "upload_microsoft_drive_file",
        "write_microsoft_workbook_range",
    },
    "google": {
        "add_google_doc_comment",
        "append_google_sheet_rows",
        "append_or_update_google_sheet_rows",
        "clear_google_sheet_values",
        "complete_google_task",
        "create_gmail_draft",
        "create_google_chat_space",
        "create_google_event",
        "create_google_task",
        "delete_google_event",
        "delete_google_sheet_rows",
        "delete_google_task",
        "edit_google_doc",
        "format_google_doc",
        "modify_gmail_labels",
        "replace_google_doc_content",
        "reply_google_doc_comment",
        "resolve_google_doc_comment",
        "send_google_chat_message",
        "trash_gmail",
        "update_google_event",
        "update_google_sheet_rows",
        "update_google_sheet_values",
        "update_google_task",
        "upload_google_drive_file",
    },
    "whatsapp": {
        "delete_whatsapp_message",
        "edit_whatsapp_message",
        "mark_whatsapp_message_read",
        "react_whatsapp_message",
    },
}

_LOG_CALLS = {"log_account_send", "record_proactive_send"}


def _toolsets() -> Iterator[tuple[str, list[ToolDefinition], dict[str, Any]]]:
    """``(integration provider, definitions, handlers)`` for every integration an agent account can use."""
    tokens = [(p, build_dummy_token(p)) for p in sorted({a.integration_provider for a in providers().values()})]
    for provider, token in [*tokens, ("whatsapp", GATEWAY_TOKEN)]:
        executor = CallableToolExecutor()
        definitions = PROVIDER_TOOLS[provider](token, executor, integration_id=INTEGRATION_ID)
        assert definitions, provider
        yield provider, definitions, executor._handlers


def _codes(code: types.CodeType) -> Iterator[types.CodeType]:
    yield code
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            yield from _codes(const)


def _reaches_the_log(function: Any, seen: set[int]) -> bool:
    """Whether *function*, or a local helper it closes over, calls the log of the messages sent."""
    if not isinstance(function, types.FunctionType) or id(function) in seen:
        return False
    seen.add(id(function))
    if any(_LOG_CALLS & set(code.co_names) for code in _codes(function.__code__)):
        return True
    return any(_reaches_the_log(cell.cell_contents, seen) for cell in function.__closure__ or ())


async def test_every_tool_that_writes_is_known_as_a_send_or_not():
    unclassified = {
        f"{provider}: {definition.name}"
        for provider, definitions, _handlers in _toolsets()
        for definition in definitions
        if definition.effects.access != "read"
        and definition.name not in SENDS.get(provider, set()) | OTHER_WRITES.get(provider, set())
    }
    assert not unclassified, (
        "Name each tool in SENDS (it sends a message in the account's name, and calls the log) "
        f"or in OTHER_WRITES (it does not): {sorted(unclassified)}"
    )


async def test_every_send_calls_the_log_of_the_messages_sent():
    built: dict[str, set[str]] = {}
    silent: set[str] = set()
    for provider, _definitions, handlers in _toolsets():
        for name in SENDS.get(provider, set()) & handlers.keys():
            built.setdefault(provider, set()).add(name)
            if not _reaches_the_log(handlers[name], set()):
                silent.add(f"{provider}: {name}")
    assert not silent, f"These sends never reach the account's activity log: {sorted(silent)}"
    assert built == SENDS, "a send named here no longer exists"


# -- the log, recorded --------------------------------------------------------


@pytest.fixture
def logged(monkeypatch) -> list[dict[str, Any]]:
    """The entries handed to the activity log of the agent accounts."""
    entries: list[dict[str, Any]] = []

    async def _record(integration_id, **kwargs):
        assert integration_id == INTEGRATION_ID
        entries.append(kwargs)
        return 1

    monkeypatch.setattr(sent_log, "record_proactive_send", _record)
    return entries


class _Answer:
    status_code = 201

    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def json(self) -> Any:
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


async def _call(executor: CallableToolExecutor, name: str, **arguments: Any) -> str:
    return (await executor.execute_tool(ToolCall(id="c1", name=name, arguments=arguments))).content


def _files(ref: FileRef) -> FileContext:
    return FileContext.from_file_refs([ref])


# -- Teams: the first message of a new chat -----------------------------------


@pytest.fixture
def teams(monkeypatch):
    """Graph answered in memory; ``message`` and ``error`` are what the message post gets."""
    state = SimpleNamespace(message={"id": "m-1"}, error=None, posts=[])

    async def _graph(_client, method, url, _provider, _action, **kwargs):
        if method == "get" and url.endswith("/me"):
            return _Answer({"id": "me-1", "displayName": "Desk", "userPrincipalName": "desk@example.com"}), None
        if method == "post" and url.endswith("/chats"):
            return _Answer({"id": "19:c@thread.v2", "createdDateTime": "2020-01-01T00:00:00Z"}), None
        assert method == "post" and url.endswith("/messages"), url
        state.posts.append(kwargs["json"])
        return (None, state.error) if state.error else (_Answer(state.message), None)

    monkeypatch.setattr(ms._common, "safe_request", _graph)
    executor = CallableToolExecutor()
    ms.build_tools("token", executor, integration_id=INTEGRATION_ID, send_origin=ORIGIN)
    state.executor = executor
    return state


@pytest.mark.parametrize(
    ("arguments", "opening", "recipients", "kind", "topic"),
    [
        ({"members": "ann@example.com"}, "Existing 1:1 chat reused", ["ann@example.com"], "direct", None),
        (
            {"members": "ann@example.com, bob@example.com", "topic": "Launch"},
            "Chat created.",
            ["ann@example.com", "bob@example.com"],
            "group",
            "Launch",
        ),
    ],
)
async def test_the_first_message_of_a_chat_is_one_entry_of_the_log(
    teams, logged, arguments, opening, recipients, kind, topic
):
    answer = await _call(teams.executor, "create_microsoft_chat", message="Hello", **arguments)
    assert answer.startswith(opening)
    assert " Initial message sent. Message ID: m-1." in answer
    assert logged == [
        {
            "provider": "microsoft_teams",
            "tool": "create_microsoft_chat",
            "conversation_id": "19:c@thread.v2",
            "conversation_type": kind,
            "conversation_name": topic,
            "message_id": "m-1",
            "text": "Hello",
            "recipients": recipients,
            "error": None,
            "origin": ORIGIN,
            "thread_route": None,
        }
    ]


async def test_a_refused_first_message_is_one_failed_entry(teams, logged):
    teams.error = "Error: 403 Forbidden"
    answer = await _call(teams.executor, "create_microsoft_chat", members="ann@example.com", message="Hello")
    assert "(Initial message failed: Error: 403 Forbidden)" in answer
    assert "Initial message sent." not in answer
    (entry,) = logged
    assert entry["error"] == "Error: 403 Forbidden" and entry["message_id"] is None and entry["text"] == "Hello"


async def test_a_chat_opened_without_a_message_is_not_a_send(teams, logged):
    await _call(teams.executor, "create_microsoft_chat", members="ann@example.com")
    assert logged == [] and teams.posts == []


@pytest.mark.parametrize("body", [ValueError("not JSON"), ["not an object"], {}])
async def test_a_first_message_graph_accepted_is_sent_whatever_its_answer_reads(teams, logged, body):
    # microsoft_notify sends again what it does not read as sent.
    teams.message = body
    answer = await _call(teams.executor, "create_microsoft_chat", members="ann@example.com", message="Hello")
    assert microsoft_notify._SENT["create_microsoft_chat"] in answer and "Message ID" not in answer
    (entry,) = logged
    assert entry["error"] is None and entry["message_id"] is None


async def test_a_log_and_a_loop_record_that_fail_never_fail_the_first_message(teams, monkeypatch):
    def _down(*_args, **_kwargs):
        raise RuntimeError("down")

    monkeypatch.setattr(sent_log, "async_session", _down)
    monkeypatch.setattr(agent_posts, "redis_client", _down)
    bound = agent_posts.set_posting_assignment("assignment-1")
    try:
        answer = await _call(teams.executor, "create_microsoft_chat", members="ann@example.com", message="Hello")
    finally:
        agent_posts.reset_posting_assignment(bound)
    assert " Initial message sent. Message ID: m-1." in answer


async def test_the_first_message_of_an_assignment_s_run_is_its_own_post(teams, logged, monkeypatch):
    stored: dict[str, str] = {}

    async def _set(key, value, ex=None):
        stored[key] = value

    async def _get(key):
        return stored.get(key)

    redis = SimpleNamespace(set=_set, get=_get)
    monkeypatch.setattr(agent_posts, "redis_client", AsyncMock(return_value=redis))
    bound = agent_posts.set_posting_assignment("assignment-1")
    try:
        await _call(teams.executor, "create_microsoft_chat", members="ann@example.com", message="Hello")
    finally:
        agent_posts.reset_posting_assignment(bound)
    assert await is_agent_teams_chat_post(redis, "19:c@thread.v2", "m-1", "assignment-1")
    assert not await is_agent_teams_chat_post(redis, "19:c@thread.v2", "m-1", "assignment-2")


# -- Gmail --------------------------------------------------------------------


def _b64url(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode()


ORIGINAL = {
    "id": "m0",
    "threadId": "t1",
    "payload": {
        "headers": [
            {"name": "Subject", "value": "Plan"},
            {"name": "From", "value": "Alice <alice@example.com>"},
            {"name": "Message-ID", "value": "<m0@example.com>"},
        ]
    },
}
DRAFT = {
    "threadId": "t7",
    "payload": {
        "mimeType": "text/plain",
        "headers": [
            {"name": "To", "value": "Ann <ann@example.com>"},
            {"name": "Cc", "value": "bob@example.com"},
            {"name": "Bcc", "value": "hidden@example.com"},
            {"name": "Subject", "value": "Drafted"},
        ],
        "body": {"data": _b64url("As written in the draft")},
    },
}


@pytest.fixture
def gmail(monkeypatch):
    """Gmail answered in memory; ``sent`` and ``error`` are what a send gets, ``draft`` what the draft read does."""
    state = SimpleNamespace(sent={"id": "m1", "threadId": "t1"}, error=None, draft=DRAFT, sends=[])

    async def _api(_client, method, url, _provider, _action, **_kwargs):
        if method == "post":
            assert "/send" in url, url
            state.sends.append(url)
            return (None, state.error) if state.error else (_Answer(state.sent), None)
        if "/drafts/" in url:
            return (None, state.draft) if isinstance(state.draft, str) else (_Answer({"message": state.draft}), None)
        return _Answer({"messages": [ORIGINAL]} if "/threads/" in url else ORIGINAL), None

    monkeypatch.setattr(google, "safe_request", _api)
    executor = CallableToolExecutor()
    google.build_tools("token", executor, integration_id=INTEGRATION_ID, send_origin=ORIGIN)
    state.executor = executor
    return state


GMAIL_SENDS = [
    (
        "send_gmail",
        {"to": "Ann <ann@example.com>", "cc": "bob@example.com", "bcc": "x@example.com", "subject": "Hi", "body": "B"},
        ("Hi", "B", ["ann@example.com", "bob@example.com"]),
    ),
    ("reply_gmail", {"message_id": "m0", "body": "Sure"}, ("Re: Plan", "Sure", ["alice@example.com"])),
]


@pytest.mark.parametrize("attached", [False, True])
@pytest.mark.parametrize(("tool", "arguments", "expected"), GMAIL_SENDS)
async def test_a_gmail_send_is_one_entry_of_the_log(gmail, logged, tool, arguments, expected, attached):
    if attached:
        ref = FileRef.from_bytes(data=b"pdf", filename="report.pdf", content_type="application/pdf")
        gmail.executor.file_context = _files(ref)
        arguments = {**arguments, "attachment_file_ids": [ref.file_id]}
    answer = await _call(gmail.executor, tool, **arguments)
    assert "Message ID: m1." in answer
    assert ["/upload/" in url for url in gmail.sends] == [attached]
    subject, text, recipients = expected
    assert logged == [
        {
            "provider": "google_gmail",
            "tool": tool,
            "conversation_id": "t1",
            "conversation_name": subject,
            "message_id": "m1",
            "text": text,
            "recipients": recipients,
            "error": None,
            "origin": ORIGIN,
        }
    ]

    logged.clear()
    gmail.error = "Error: 403 Forbidden"
    assert await _call(gmail.executor, tool, **arguments) == "Error: 403 Forbidden"
    (failed,) = logged
    assert failed["error"] == "Error: 403 Forbidden" and failed["message_id"] is None and failed["text"] == text


async def test_a_gmail_draft_is_logged_with_what_it_held(gmail, logged):
    assert await _call(gmail.executor, "send_gmail_draft", draft_id="d1") == "Draft sent. Message ID: m1."
    (entry,) = logged
    assert (entry["tool"], entry["message_id"], entry["error"]) == ("send_gmail_draft", "m1", None)
    assert entry["recipients"] == ["ann@example.com", "bob@example.com"]
    assert (entry["conversation_name"], entry["text"]) == ("Drafted", "As written in the draft")

    logged.clear()
    gmail.error = "Error: 404"
    assert await _call(gmail.executor, "send_gmail_draft", draft_id="d1") == "Error: 404"
    (failed,) = logged
    assert (failed["error"], failed["conversation_id"]) == ("Error: 404", "t7")


@pytest.mark.parametrize("draft", ["Error: 500", {}, {"payload": {"headers": [{"no": "name"}]}}, ["not an object"]])
async def test_a_gmail_draft_that_cannot_be_read_is_sent_and_logged(gmail, logged, draft):
    gmail.draft = draft
    assert await _call(gmail.executor, "send_gmail_draft", draft_id="d1") == "Draft sent. Message ID: m1."
    (entry,) = logged
    assert entry["error"] is None and entry["recipients"] == []
    assert entry["text"] == "Draft d1: content unavailable, it could not be read before it was sent."


@pytest.mark.parametrize(
    ("tool", "arguments"), [*[(t, a) for t, a, _e in GMAIL_SENDS], ("send_gmail_draft", {"draft_id": "d1"})]
)
async def test_a_gmail_send_with_an_unreadable_answer_is_still_sent(gmail, logged, tool, arguments):
    gmail.sent = ValueError("not JSON")
    assert " sent" in await _call(gmail.executor, tool, **arguments)
    (entry,) = logged
    assert entry["error"] is None and entry["message_id"] is None


@pytest.mark.parametrize("provider", ["google", "microsoft", "whatsapp"])
async def test_the_tool_build_names_the_integration_and_the_run_of_a_send(monkeypatch, provider):
    from app.services import integration_tools
    from tests.test_integration_scope_enforcement import _IntegrationDb

    row = SimpleNamespace(id=uuid.UUID(INTEGRATION_ID), name="Work", description=None, auth_type="oauth")
    monkeypatch.setattr(integration_tools, "_parallel_refresh_expiring_tokens", AsyncMock(return_value=({}, set())))
    monkeypatch.setattr(integration_tools, "_get_token", AsyncMock(return_value="token"))
    seen: list[dict] = []
    monkeypatch.setitem(integration_tools.PROVIDER_TOOLS, provider, lambda _t, _e, **kwargs: seen.append(kwargs) or [])
    await integration_tools.build_integration_tools(
        _IntegrationDb(row),
        ToolBindings({provider: [INTEGRATION_ID]}, basis=BindingBasis.CALLER_CHECKED, reason="test"),
        context=dict(ORIGIN),
    )
    (kwargs,) = seen
    assert (kwargs["integration_id"], kwargs["send_origin"]) == (INTEGRATION_ID, ORIGIN)


# -- WhatsApp linked-device gateway -------------------------------------------


@pytest.mark.parametrize(
    ("tool", "arguments", "text"),
    [
        ("send_whatsapp_message", {"text": "Hi"}, "Hi"),
        ("send_whatsapp_media", {"caption": "Here"}, "[document report.pdf] Here"),
        ("send_whatsapp_poll", {"title": "When?", "options": ["Mon", "Tue"]}, "[poll When?] Mon | Tue"),
    ],
)
async def test_a_gateway_send_is_one_entry_of_the_log(monkeypatch, logged, tool, arguments, text):
    state = SimpleNamespace(error=None)

    async def _api(*_args, **_kwargs):
        return (None, state.error) if state.error else (_Answer({"message": {"id": "w1"}}), None)

    monkeypatch.setattr(whatsapp_gateway, "safe_request", _api)
    monkeypatch.setattr(whatsapp_gateway, "pace_send", AsyncMock(return_value=None))
    ref = FileRef.from_bytes(data=b"pdf", filename="report.pdf", content_type="application/pdf")
    executor = CallableToolExecutor()
    executor.file_context = _files(ref)
    whatsapp.build_tools(GATEWAY_TOKEN, executor, integration_id=INTEGRATION_ID, send_origin=ORIGIN)
    if tool == "send_whatsapp_media":
        arguments = {**arguments, "file_id": ref.file_id}

    await _call(executor, tool, to="+33611111111", **arguments)
    await _call(executor, tool, to="120363025555555555@g.us", **arguments)
    state.error = "Error: 500"
    await _call(executor, tool, to="33611111111@s.whatsapp.net", **arguments)
    assert [(e["conversation_id"], e["conversation_type"], e["message_id"], e["error"]) for e in logged] == [
        ("33611111111", "direct", "w1", None),
        ("120363025555555555@g.us", "group", "w1", None),
        ("33611111111", "direct", None, "Error: 500"),
    ]
    assert all((e["provider"], e["tool"], e["text"], e["origin"]) == ("whatsapp", tool, text, ORIGIN) for e in logged)
