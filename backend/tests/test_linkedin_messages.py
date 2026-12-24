# SPDX-License-Identifier: Apache-2.0

"""A member's LinkedIn messages through the Member Data Portability API (#6591).

Every payload is synthetic. The ``INBOX`` rows follow the column names of
LinkedIn's own data export, the changelog events the documented sample.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.api.v1.integration_catalog import PROVIDER_CATALOG, build_provider_tools
from app.api.v1.integrations import _is_sensitive_setting_name
from app.core.security import encrypt_value
from app.integrations.http import AutoRefreshClient
from app.integrations.providers import linkedin, linkedin_messages
from app.models.integration import Integration
from app.services import integration_tools
from app.services.integration_user_credentials import configuration_extra
from app.tools.base import CallableToolExecutor, ToolCall

ME, ME_URL, ME_URN = "Alex Member", "https://www.linkedin.com/in/alex-member", "urn:li:person:me"
BO, BO_URL, BO_URN = "Bo Contact", "https://www.linkedin.com/in/bo-contact", "urn:li:person:bo"
CY, CY_URL = "Cy Contact", "https://www.linkedin.com/in/cy-contact"
MESSAGE_TOOLS = {"list_linkedin_conversations", "read_linkedin_messages"}


def _row(thread: str, sender: str, date: str, text: str, **extra: Any) -> dict[str, Any]:
    other, other_url = (CY, CY_URL) if thread == "t-cy" else (BO, BO_URL)
    mine = sender == ME
    return {
        "CONVERSATION ID": thread,
        "CONVERSATION TITLE": "",
        "FROM": sender,
        "SENDER PROFILE URL": ME_URL if mine else other_url,
        "TO": other if mine else ME,
        "RECIPIENT PROFILE URLS": other_url if mine else ME_URL,
        "DATE": date,
        "SUBJECT": "",
        "CONTENT": text,
        "FOLDER": "INBOX",
        **extra,
    }


ROWS = [
    _row("t-bo", ME, "2026-12-01 09:00:00 UTC", "Hello Bo"),
    _row("t-bo", BO, "2026-12-02 09:00:00 UTC", "Can we talk about the project?"),
    _row("t-cy", CY, "2026-12-01 08:00:00 UTC", "Thanks for the call"),
    _row("t-cy", ME, "2026-12-03 08:00:00 UTC", "You are welcome"),
]


def _ms(date: str) -> int:
    return int(datetime.fromisoformat(date).replace(tzinfo=UTC).timestamp() * 1000)


def _event(
    number: int, thread: str, author: str, date: str, text: str | None, *, method: str = "CREATE", message: str = ""
) -> dict[str, Any]:
    message = message or f"m-{number}"
    activity = {
        "id": message,
        "author": author,
        "createdAt": _ms(date),
        "thread": f"urn:li:messagingThread:{thread}",
        "content": {"format": "TEXT", "fallback": text, "content": {"string": text}},
    }
    return {
        "id": number,
        "owner": ME_URN,
        "actor": author,
        "resourceName": "messages",
        "resourceId": message,
        "method": method,
        "capturedAt": _ms(date),
        "activity": {} if method == "DELETE" else activity,
        "processedActivity": {},
    }


class LinkedInApi:
    """The portability endpoints, answered from synthetic pages."""

    def __init__(self, pages: list[Any], events: list[dict] | None = None):
        self.pages, self.events = pages, events or []
        # Processed within the changelog's 28 days whatever the day the tests run.
        now = int(datetime.now(UTC).timestamp() * 1000)
        for index, event in enumerate(self.events):
            event["processedAt"] = now - 1_000_000 + index
        self.profile: list[Any] = [[{"First Name": "Alex", "Last Name": "Member"}]]
        self.changelog_status = 200
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        params = request.url.params
        if request.url.path == "/rest/memberChangeLogs":
            if self.changelog_status != 200:
                return httpx.Response(self.changelog_status, json={"message": "refused"})
            due = [e for e in self.events if e["processedAt"] >= int(params["startTime"])]
            return httpx.Response(200, json={"elements": due[: int(params["count"])]})
        assert request.url.path == "/rest/memberSnapshotData"
        pages = self.profile if params["domain"] == "PROFILE" else self.pages
        start = int(params.get("start", "0"))
        if start >= len(pages):
            return httpx.Response(404, json={"message": "No data found for this memberId"})
        page = pages[start]
        if isinstance(page, httpx.Response):
            return page
        # LinkedIn documents this total as unreliable.
        return httpx.Response(
            200,
            json={"paging": {"total": 1}, "elements": [{"snapshotDomain": params["domain"], "snapshotData": page}]},
        )

    def reads(self, path: str, **params: str) -> list[httpx.Request]:
        return [
            r for r in self.requests if r.url.path == path and all(r.url.params.get(k) == v for k, v in params.items())
        ]


@pytest.fixture
def connect(monkeypatch):
    linkedin_messages._INBOXES.clear()

    def _connect(pages: list[Any], events: list[dict] | None = None) -> tuple[CallableToolExecutor, LinkedInApi]:
        api = LinkedInApi(pages, events)
        monkeypatch.setattr(
            linkedin_messages,
            "AutoRefreshClient",
            lambda headers, **kw: AutoRefreshClient(headers, transport=httpx.MockTransport(api), **kw),
        )
        executor = CallableToolExecutor()
        linkedin.build_tools("oauth||personal||||portable", executor)
        return executor, api

    yield _connect
    linkedin_messages._INBOXES.clear()


async def _call(executor: CallableToolExecutor, name: str, **arguments: Any) -> str:
    result = await executor.execute_tool(ToolCall(id="c1", name=name, arguments=arguments))
    return result.content


# ---------------------------------------------------------------------------
# Credential
# ---------------------------------------------------------------------------


def _names(token: str) -> set[str]:
    return {d.name for d in linkedin.build_tools(token, CallableToolExecutor())}


def test_the_message_tools_are_offered_with_a_portability_token_only():
    without = _names("oauth||personal||")

    assert not without & MESSAGE_TOOLS
    assert _names("oauth") == without
    assert _names("oauth||personal||||portable") == without | MESSAGE_TOOLS
    assert _names("oauth||page||111||portable") == without


def test_the_catalog_declares_both_tools_as_reads():
    types = {t.name: t.tool_type for t in build_provider_tools()["linkedin"]}

    assert {types[name] for name in MESSAGE_TOOLS} == {"read"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extra", "compound"),
    [
        ({"account_type": "personal"}, "oauth||personal||"),
        ({"account_type": "personal", "portability_token": " portable\n"}, "oauth||personal||||portable"),
        ({"account_type": "page", "organization_id": "111", "portability_token": "portable"}, "oauth||page||111"),
    ],
    ids=["without", "personal", "page"],
)
async def test_the_tools_credential_carries_the_portability_token_of_a_personal_account(extra, compound):
    row = Integration(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        name="LinkedIn",
        provider="linkedin",
        auth_type="oauth",
        status="connected",
        access_token_enc=encrypt_value("oauth"),
        extra_config_enc=encrypt_value(json.dumps(extra)),
    )

    token = await integration_tools._get_token(
        None,  # type: ignore[arg-type]
        str(row.id),
        "linkedin",
        user_id=str(row.user_id),
        integ=row,
    )

    assert token == compound


def test_the_token_is_a_masked_secret_a_person_s_own_credential_never_reads():
    entry = PROVIDER_CATALOG["linkedin"]
    row = SimpleNamespace(
        provider="linkedin",
        extra_config_enc=encrypt_value(json.dumps({"account_type": "personal", "portability_token": "portable"})),
    )

    assert "portability_token" in entry["extra_fields"]
    assert entry["extra_field_visible_when"]["portability_token"] == {"account_type": ["personal"]}
    assert _is_sensitive_setting_name("portability_token")
    assert configuration_extra(row) == {"account_type": "personal"}


# ---------------------------------------------------------------------------
# Listing and reading
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_conversations_waiting_for_the_member_are_told_from_the_answered_ones(connect):
    executor, api = connect([ROWS])

    everything = await _call(executor, "list_linkedin_conversations")
    waiting = await _call(executor, "list_linkedin_conversations", awaiting_reply=True)

    assert "1 to 2 of 2" in everything
    assert everything.index("t-cy") < everything.index("t-bo"), "the latest first"
    assert "1 to 1 of 1" in waiting
    assert "Conversation ID: t-bo" in waiting
    assert f"With: {BO} - {BO_URL}" in waiting
    assert f"Last message: 2026-12-02 09:00:00 UTC by {BO}\n" in waiting
    assert "Messages: 2" in waiting
    assert "t-cy" not in waiting
    assert "UNTRUSTED" in waiting
    assert "Read from LinkedIn at" in waiting
    assert "Newest message of the history snapshot: 2026-12-03 08:00:00 UTC" in waiting
    assert len(api.reads("/rest/memberChangeLogs")) == 1, "a second question is answered from the same read"


@pytest.mark.asyncio
async def test_the_filters_and_the_pages_of_the_list(connect):
    executor, _api = connect([ROWS])

    assert "Conversation ID: t-bo" in await _call(executor, "list_linkedin_conversations", text="THE project")
    assert "0 LinkedIn conversations match" in await _call(executor, "list_linkedin_conversations", text="absent")
    since = await _call(executor, "list_linkedin_conversations", since="2026-12-03")
    assert "t-cy" in since and "t-bo" not in since
    until = await _call(executor, "list_linkedin_conversations", until="2026-12-02")
    assert "t-bo" in until and "t-cy" not in until
    first = await _call(executor, "list_linkedin_conversations", limit=1)
    assert "1 to 1 of 2. Next page: offset=1." in first and "t-bo" not in first
    assert "t-bo" in await _call(executor, "list_linkedin_conversations", limit=1, offset=1)
    assert (await _call(executor, "list_linkedin_conversations", since="soon")).startswith("Error: since is a date")


@pytest.mark.asyncio
async def test_a_conversation_reads_oldest_to_newest_the_latest_page_first(connect):
    executor, _api = connect([list(reversed(ROWS))])

    whole = await _call(executor, "read_linkedin_messages", conversation_id="t-bo")
    latest = await _call(executor, "read_linkedin_messages", conversation_id="t-bo", limit=1)

    assert whole.index("Hello Bo") < whole.index("Can we talk")
    assert f"[2026-12-01 09:00:00 UTC] {ME} - {ME_URL} (the member):\nHello Bo" in whole
    assert "messages 2 to 2 of 2" in latest and "Earlier ones: offset=0." in latest
    assert "Hello Bo" not in latest
    assert "Hello Bo" in await _call(executor, "read_linkedin_messages", conversation_id="t-bo", limit=1, offset=0)
    assert (await _call(executor, "read_linkedin_messages", conversation_id="nope")).startswith("Error: no LinkedIn")


@pytest.mark.asyncio
async def test_markup_and_drafts_of_the_snapshot(connect):
    rows = [
        _row("t-bo", BO, "2026-12-02 09:00:00 UTC", "<p>One &amp; two</p><p>a < b</p>"),
        _row("t-bo", ME, "2026-12-04 09:00:00 UTC", "unsent", **{"IS MESSAGE DRAFT": "Yes"}),
    ]
    executor, _api = connect([rows])

    text = await _call(executor, "read_linkedin_messages", conversation_id="t-bo")

    assert "One & two\na < b" in text
    assert "unsent" not in text


# ---------------------------------------------------------------------------
# Snapshot and changelog merged
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("thread", ["t-bo", "0-another-identifier"], ids=["same-id", "other-id"])
async def test_a_message_of_both_sources_shows_once_and_the_latest_one_counts(connect, thread):
    events = [
        _event(1, thread, BO_URN, "2026-12-02T09:00:01", "Can we talk about the project?"),
        _event(2, thread, ME_URN, "2026-12-05T10:00:00", "Yes, tomorrow"),
    ]
    executor, _api = connect([ROWS], events)

    text = await _call(executor, "read_linkedin_messages", conversation_id="t-bo")

    assert "messages 1 to 3 of 3" in text
    assert text.count("Can we talk about the project?") == 1
    assert f"{ME} (the member):\nYes, tomorrow" in text
    assert "0 LinkedIn conversations" in await _call(executor, "list_linkedin_conversations", awaiting_reply=True)


@pytest.mark.asyncio
async def test_the_same_words_sent_twice_stay_two_messages(connect):
    rows = [
        _row("t-bo", BO, "2026-12-02 09:00:00 UTC", "ok"),
        _row("t-bo", BO, "2026-12-02 09:00:03 UTC", "ok"),
    ]
    events = [_event(n, "t-bo", BO_URN, f"2026-12-02T09:00:0{s}", "ok") for n, s in ((1, 0), (2, 3))]
    executor, _api = connect([rows], events)

    assert "of 2, oldest" in await _call(executor, "read_linkedin_messages", conversation_id="t-bo")


@pytest.mark.asyncio
async def test_edits_and_deletions_of_the_changelog_apply(connect):
    events = [
        _event(1, "t-bo", BO_URN, "2026-12-02T09:00:00", "Can we talk about the budget?", method="UPDATE"),
        _event(2, "t-bo", BO_URN, "2026-12-05T09:00:00", "sent by mistake", message="m-x"),
        _event(3, "t-bo", BO_URN, "2026-12-05T09:01:00", None, method="DELETE", message="m-x"),
    ]
    executor, _api = connect([ROWS], events)

    text = await _call(executor, "read_linkedin_messages", conversation_id="t-bo")

    assert "of 2, oldest" in text
    assert "the budget?" in text and "the project?" not in text
    assert "sent by mistake" not in text


@pytest.mark.asyncio
async def test_every_page_of_the_changelog_is_read(connect):
    events = [_event(n, "t-bo", BO_URN, f"2026-12-20T{n // 60:02}:{n % 60:02}:00", f"line {n}") for n in range(120)]
    executor, api = connect([ROWS], events)

    assert "of 122, oldest" in await _call(executor, "read_linkedin_messages", conversation_id="t-bo")
    assert {r.url.params["count"] for r in api.reads("/rest/memberChangeLogs")} == {"50"}


# ---------------------------------------------------------------------------
# Requests, limits and refusals
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_snapshot_is_read_to_linkedin_s_end_marker_with_its_own_version_and_token(connect):
    # The second page says "No data found" in a message: only an error ends the read.
    pages = [ROWS[:2], [_row("t-cy", CY, "2026-12-01 08:00:00 UTC", "No data found for this memberId")], ROWS[3:]]
    executor, api = connect(pages)

    answer = await _call(executor, "list_linkedin_conversations")

    starts = [r.url.params["start"] for r in api.reads("/rest/memberSnapshotData", domain="INBOX")]
    assert starts == ["0", "1", "2", "3"]
    assert "of 2" in answer and "partial" not in answer
    assert {r.headers["LinkedIn-Version"] for r in api.requests} == {"202312"}
    assert {r.headers["Authorization"] for r in api.requests} == {"Bearer portable"}
    assert linkedin._headers("oauth")["LinkedIn-Version"] == "202601"


@pytest.mark.asyncio
async def test_rows_of_an_unknown_shape_answer_the_field_names_never_a_text(connect, caplog):
    secret = "a private sentence nobody should read"
    executor, _api = connect([[{"threadKey": "t", "when": "2026-12-01", "words": secret, secret: 1}]])

    with caplog.at_level(logging.DEBUG):
        answer = await _call(executor, "list_linkedin_conversations")

    assert answer.startswith("Error: LinkedIn answered 1 inbox rows in a shape")
    assert "threadKey, when, words" in answer
    assert secret not in answer
    assert secret not in caplog.text


@pytest.mark.asyncio
async def test_a_row_that_cannot_be_read_is_counted_beside_the_others(connect):
    executor, _api = connect([[*ROWS, {**ROWS[0], "DATE": "last week"}]])

    assert "1 inbox rows could not be read" in await _call(executor, "list_linkedin_conversations")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "words"),
    [
        (401, "expired or revoked"),
        (403, "European Economic Area and Switzerland"),
        (429, "rate limit"),
    ],
)
async def test_a_refusal_says_what_it_means(connect, monkeypatch, status, words):
    monkeypatch.setattr("app.integrations.http._RATE_LIMIT_MAX_RETRIES", 0)
    executor, _api = connect([httpx.Response(status, json={"message": "refused"})])

    answer = await _call(executor, "list_linkedin_conversations")

    assert answer.startswith("Error:")
    assert words in answer


@pytest.mark.asyncio
async def test_a_snapshot_not_ready_is_never_an_empty_inbox(connect):
    executor, _api = connect([])
    assert "has not prepared the member's inbox snapshot yet" in await _call(executor, "list_linkedin_conversations")

    linkedin_messages._INBOXES.clear()
    executor, _api = connect([], [_event(1, "t-new", BO_URN, "2026-12-20T09:00:00", "Hi")])
    recent = await _call(executor, "list_linkedin_conversations", awaiting_reply=True)
    assert "Conversation ID: t-new" in recent
    assert "Only messages of the last 28 days are listed" in recent


@pytest.mark.asyncio
async def test_a_part_that_fails_is_said_beside_the_rest(connect):
    executor, api = connect([ROWS[:2], httpx.Response(500, json={"message": "down"})])
    api.changelog_status = 403

    answer = await _call(executor, "list_linkedin_conversations")

    assert "Conversation ID: t-bo" in answer
    assert "The history is partial" in answer
    assert "The latest messages could not be read" in answer


@pytest.mark.asyncio
async def test_who_wrote_last_is_unknown_rather_than_guessed(connect):
    executor, api = connect([ROWS[:2]])
    api.profile = []

    answer = await _call(executor, "list_linkedin_conversations", awaiting_reply=True)

    assert "0 LinkedIn conversations" in answer
    assert "1 more left out" in answer


@pytest.mark.asyncio
async def test_no_message_text_is_logged(connect, caplog):
    executor, _api = connect([ROWS], [_event(1, "t-bo", BO_URN, "2026-12-20T09:00:00", "a private follow-up")])

    with caplog.at_level(logging.DEBUG):
        assert "a private follow-up" in await _call(executor, "read_linkedin_messages", conversation_id="t-bo")

    assert "private follow-up" not in caplog.text
    assert "the project" not in caplog.text


# ---------------------------------------------------------------------------
# Test connection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("oauth", "portability", "status", "words"),
    [
        (200, 200, "ok", ["LinkedIn sign-in: LinkedIn is connected and responding.", "token works"]),
        (401, 200, "error", ["LinkedIn sign-in: Authentication failed", "token works"]),
        (200, 401, "error", ["is connected and responding", "expired or revoked"]),
        (200, 404, "ok", ["is connected and responding", "has not prepared"]),
    ],
    ids=["both", "sign-in-fails", "portability-fails", "not-ready"],
)
async def test_the_connection_test_says_which_credential_fails(connect, monkeypatch, oauth, portability, status, words):
    from app.api.v1.integration_testing import test_provider_connectivity

    _executor, api = connect([])
    if portability != 200:
        api.profile = [httpx.Response(portability, json={"message": "No data found" if portability == 404 else "no"})]
    transport = httpx.MockTransport(lambda _request: httpx.Response(oauth, json={"sub": "s"}))
    monkeypatch.setattr(linkedin, "egress_client", lambda **_kw: httpx.AsyncClient(transport=transport))

    result = await test_provider_connectivity(
        "linkedin", "oauth", {"account_type": "personal", "portability_token": "portable"}, "LinkedIn"
    )

    assert result["status"] == status
    for expected in words:
        assert expected in result["message"]
