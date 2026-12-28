"""The exact answers of the webhook receivers for each provider's deliveries.

One table per rule: which signature or token header authenticates a delivery and
what a refusal says, which event key a delivery is given, which id deduplicates
it and which headers never reach a stored run. When a delivery carries the marks
of several providers, the first one of the table answers.
"""

from __future__ import annotations

import itertools
import json
import time
import uuid
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.api.v1 import webhooks

SECRET = "webhook-secret"

#: ``(name, headers, refusal of a wrong value)``, in the order they are read.
SCHEMES: tuple[tuple[str, dict[str, str], str], ...] = (
    ("github", {"X-Hub-Signature-256": "sha256=00"}, "Invalid GitHub signature"),
    (
        "slack",
        {"X-Slack-Signature": "v0=00", "X-Slack-Request-Timestamp": str(int(time.time()))},
        "Invalid Slack signature",
    ),
    ("linkedin", {"X-LI-Signature": "00"}, "Invalid LinkedIn signature"),
    ("hubspot", {"X-HubSpot-Signature": "00"}, "Invalid HubSpot v1 signature"),
    ("perk", {"Tk-Signature": "00"}, "Invalid Perk webhook signature"),
    ("aikido", {"X-Aikido-Webhook-Signature": "00"}, "Invalid Aikido webhook signature: "),
    ("airwallex", {"x-timestamp": "1", "X-Signature": "00"}, "Invalid Airwallex webhook signature: "),
    ("spendesk", {"x-spendesk-webhook-signature": "00"}, "Invalid Spendesk webhook signature: "),
    ("token", {"X-Webhook-Token": "wrong"}, "Invalid webhook token"),
    ("token alias", {"X-Webhook-Secret": "wrong"}, "Invalid webhook token"),
    ("openaev", {"X-OpenAEV-Token": "wrong"}, "Invalid OpenAEV webhook token"),
    ("wiz", {"X-Wiz-Webhook-Token": "wrong"}, "Invalid Wiz webhook token"),
    ("nodezero", {"X-NodeZero-Webhook-Token": "wrong"}, "Invalid NodeZero webhook token"),
    ("generic", {"X-Signature": "00"}, "Invalid webhook signature"),
)

#: The same for the URL of one assignment, which reads fewer of them.
ASSIGNMENT_SCHEMES: tuple[tuple[str, dict[str, str], str], ...] = (
    ("token", {"X-Webhook-Token": "wrong"}, "Invalid webhook token"),
    ("token alias", {"X-Webhook-Secret": "wrong"}, "Invalid webhook token"),
    SCHEMES[0],
    SCHEMES[1],
    ("generic", {"X-Signature": "00"}, "Invalid webhook signature"),
    ("bearer", {"Authorization": "Bearer wrong"}, "Invalid webhook bearer token"),
)


def _request(headers: dict[str, str] | None = None) -> Request:
    raw = [(name.lower().encode(), value.encode()) for name, value in (headers or {}).items()]
    return Request({"type": "http", "method": "POST", "path": "/", "query_string": b"", "headers": raw})


def _refusal(check: Callable[[Request], None], headers: dict[str, str]) -> str:
    with pytest.raises(HTTPException) as refused:
        check(_request(headers))
    assert refused.value.status_code == 401
    return str(refused.value.detail)


def _integration(request: Request) -> None:
    webhooks._verify_signature(b"{}", SECRET, request)


def _assignment(request: Request) -> None:
    webhooks._verify_assignment_webhook_secret(b"{}", request, SECRET, assignment_id="a-1")


@pytest.mark.parametrize(("name", "headers", "detail"), SCHEMES, ids=[s[0] for s in SCHEMES])
def test_a_wrong_credential_is_refused_with_its_providers_words(
    name: str, headers: dict[str, str], detail: str
) -> None:
    assert _refusal(_integration, headers).startswith(detail)


def test_the_first_scheme_of_the_table_answers_a_delivery_carrying_two() -> None:
    for (_, first, detail), (other, second, _) in itertools.combinations(SCHEMES, 2):
        assert _refusal(_integration, {**second, **first}).startswith(detail), (detail, other)


def test_the_first_scheme_answers_on_the_url_of_an_assignment_too() -> None:
    for (_, first, detail), (other, second, _) in itertools.combinations(ASSIGNMENT_SCHEMES, 2):
        assert _refusal(_assignment, {**second, **first}) == detail, (detail, other)


@pytest.mark.parametrize("scheme", ["linkedin", "hubspot", "perk", "aikido", "spendesk", "openaev", "wiz", "nodezero"])
def test_the_url_of_an_assignment_reads_no_other_providers_credential(scheme: str) -> None:
    headers = next(h for name, h, _ in SCHEMES if name == scheme)
    assert _refusal(_assignment, headers).startswith("Missing webhook signature: send the assignment's secret")


def test_an_unsigned_delivery_is_refused() -> None:
    assert _refusal(_integration, {}) == "Missing webhook signature"
    assert _refusal(_integration, {"X-OpenCTI-Token": SECRET}) == "Missing webhook signature"
    assert _refusal(_integration, {"Learnworlds-Webhook-Signature": SECRET}) == "Missing webhook signature"


@pytest.mark.parametrize(
    "header",
    ["X-Webhook-Token", "X-Webhook-Secret", "X-OpenAEV-Token", "X-Wiz-Webhook-Token", "X-NodeZero-Webhook-Token"],
)
def test_the_secret_itself_authenticates_in_each_token_header(header: str) -> None:
    _integration(_request({header: SECRET}))


_AIKIDO = {"X-Aikido-Webhook-Signature": "00"}
_LEARNWORLDS = {"Learnworlds-Webhook-Signature": "v1=00"}
_SPENDESK = {"x-spendesk-webhook-signature": "00"}
_WIZ = {"X-Wiz-Webhook-Token": "t"}
_NODEZERO = {"X-NodeZero-Webhook-Token": "t"}
_RYDOO_BODY = {"eventType": "ExpenseApproved", "expenseId": "1", "companyId": "2"}
_WORKRAMP_BODY = {"eventType": "assignmentCompleted.guide", "timestamp": 1, "user": {"id": "1"}}
_LEARNWORLDS_BODY = {"type": "enrolledFreeCourse", "school_id": "s", "data": {}}
_AIRWALLEX_BODY = {"name": "payment_intent.succeeded", "account_id": "a", "data": {}}
_SPENDESK_BODY = {"event": {"entity": "payables", "eventType": "created"}}
_WIZ_BODY = {"issue": {"id": "1"}, "trigger": {"type": "Created"}}

#: ``(headers, body, key on an integration's URL, key on an assignment's own URL)``.
EVENT_KEYS: tuple[tuple[dict[str, str], dict[str, Any], str | None, str], ...] = (
    ({"X-GitHub-Event": "issues"}, {"action": "closed"}, "issues.closed", "issues.closed"),
    ({"X-GitHub-Event": "push"}, {}, "push", "push."),
    ({"X-GitHub-Event": "push"}, {"type": "event_callback"}, "push", "push."),
    ({}, {"type": "event_callback", "event": {"type": "app_mention"}}, "app_mention", ""),
    ({}, {"type": "event_callback"}, "message", ""),
    ({}, {"type": "event_callback", "event": {"type": None}}, None, ""),
    (
        {},
        {"type": "ORGANIZATION_SOCIAL_ACTION_NOTIFICATIONS", "notifications": [{"action": "COMMENT"}]},
        "linkedin.comment",
        "",
    ),
    ({}, {"type": "ORGANIZATION_SOCIAL_ACTION_NOTIFICATIONS"}, "linkedin.social_action", ""),
    (
        {},
        {"type": "ORGANIZATION_SOCIAL_ACTION_NOTIFICATIONS", "notifications": [{}]},
        "linkedin.social_action",
        "",
    ),
    (_AIKIDO, {"event_type": "issue.open.created"}, "issue_open_created", "issue_open_created"),
    ({}, {"event_type": "issue.open.created"}, "unknown", ""),
    (
        {"x-timestamp": "1"},
        _AIRWALLEX_BODY,
        "airwallex_payment_intent_succeeded",
        "airwallex_payment_intent_succeeded",
    ),
    ({}, _RYDOO_BODY, "rydoo_expense_approved", "rydoo_expense_approved"),
    ({}, _WORKRAMP_BODY, "workramp_assignment_completed_guide", "workramp_assignment_completed_guide"),
    (_LEARNWORLDS, _LEARNWORLDS_BODY, "learnworlds_enrolled_free_course", "learnworlds_enrolled_free_course"),
    ({}, _LEARNWORLDS_BODY, "enrolledFreeCourse", ""),
    (_SPENDESK, _SPENDESK_BODY, "payables_created", "payables_created"),
    (_SPENDESK, {"type": "other"}, "other", ""),
    (_WIZ, _WIZ_BODY, "wiz_issue_created", "wiz_issue_created"),
    (_NODEZERO, {"is_test": False}, "nodezero_tripwire_alert", "nodezero_tripwire_alert"),
    (_NODEZERO, {"type": "x"}, "nodezero_tripwire_unlabelled", "nodezero_tripwire_unlabelled"),
    ({}, {"type": "create", "action": "x"}, "create", "x"),
    ({}, {"action": "x"}, "x", "x"),
    ({}, {}, "unknown", ""),
    ({}, {"_opencti_event": {"event_type": "update"}, "type": "create"}, "create", "update"),
    ({}, {"_opencti_event": {"entity_type": "Report"}}, "unknown", ""),
    ({}, {"_opencti_event": "forged"}, "unknown", ""),
    # Two providers' marks on one delivery.
    ({**_AIKIDO, "X-GitHub-Event": "issues"}, {"event_type": "a.b", "action": "c"}, "issues.c", "a_b"),
    ({}, {"_opencti_event": {"event_type": "update"}, **_RYDOO_BODY}, "rydoo_expense_approved", "update"),
    (_AIKIDO, {"event_type": "a.b", **_RYDOO_BODY}, "a_b", "a_b"),
    (_WIZ, {**_WIZ_BODY, **_RYDOO_BODY}, "rydoo_expense_approved", "rydoo_expense_approved"),
    ({**_NODEZERO, **_WIZ}, _WIZ_BODY, "wiz_issue_created", "wiz_issue_created"),
    (
        {**_NODEZERO, "X-GitHub-Event": "issues"},
        {"action": "closed", "is_test": True},
        "issues.closed",
        "nodezero_tripwire_test",
    ),
)


@pytest.mark.parametrize(("headers", "body", "integration_key", "assignment_key"), EVENT_KEYS)
def test_the_event_key_of_a_delivery(
    headers: dict[str, str], body: dict[str, object], integration_key: str | None, assignment_key: str
) -> None:
    assert webhooks._extract_event_key(_request(headers), dict(body)) == integration_key
    assert webhooks._generic_webhook_event_key(dict(body), _request(headers)) == assignment_key


@pytest.mark.parametrize(
    ("body", "key"),
    [
        ({"notification_id": "n"}, "pl:opencti:n"),
        ({"notificationId": "n"}, "pl:opencti:n"),
        ({"event_id": "Ev1"}, "pl:slack:Ev1"),
        ({"eventId": 7}, "pl:hubspot:7"),
        ({"notification_id": "n", "event_id": "Ev1", "eventId": 7}, "pl:opencti:n"),
        ({"event_id": "Ev1", "eventId": 7, "id": "i", "type": "t"}, "pl:slack:Ev1"),
        ({"eventId": 7, "id": "i", "type": "t"}, "pl:hubspot:7"),
        ({"id": "i", "type": "t"}, "pl:json:t:i"),
    ],
)
def test_the_id_a_delivery_is_deduplicated_on(body: dict[str, object], key: str) -> None:
    assert webhooks._compute_webhook_dedup_key(_request(), json.dumps(body).encode(), "scope") == key


def test_the_delivery_headers_are_read_in_their_order() -> None:
    names = [
        "X-Idempotency-Key",
        "Idempotency-Key",
        "X-GitHub-Delivery",
        "Webhook-Id",
        "Svix-Id",
        "X-Hook-Signature-Id",
    ]
    for first, second in itertools.combinations(names, 2):
        key = webhooks._compute_webhook_dedup_key(_request({second: "b", first: "a"}), b"{}", "scope")
        assert key == f"hdr:{first.lower()}:a"


def test_the_headers_a_stored_run_never_carries() -> None:
    assert {
        "authorization",
        "cookie",
        "proxy-authorization",
        "tk-signature",
        "x-api-key",
        "x-hub-signature",
        "x-hub-signature-256",
        "x-hubspot-signature",
        "x-hubspot-signature-v2",
        "x-hubspot-signature-v3",
        "x-li-signature",
        "x-openaev-token",
        "x-nodezero-webhook-token",
        "x-opencti-token",
        "x-signature",
        "x-slack-signature",
        "x-webhook-secret",
        "x-webhook-token",
        "x-wiz-webhook-token",
    } == webhooks._SENSITIVE_WEBHOOK_HEADERS


class _Session:
    """A session whose every read answers one integration."""

    def __init__(self, integration: SimpleNamespace) -> None:
        self._integration = integration

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, _query: object) -> SimpleNamespace:
        return SimpleNamespace(scalar_one_or_none=lambda: self._integration)

    async def get(self, *_args: object, **_kwargs: object) -> SimpleNamespace:
        return self._integration


#: What an integration with no secret at all answers an unproven delivery on its URL.
REFUSED_WITHOUT_A_SECRET = {
    "dealhub": "Missing or invalid DealHub webhook token",
    "docusign": "Missing or invalid DocuSign Connect signature",
    "drata": "Missing or invalid Drata webhook token",
    "jira": "Missing or invalid Jira webhook token",
    "learnworlds": "Missing or invalid LearnWorlds webhook signature",
    "notion": "Missing or invalid Notion signature",
    "rydoo": "Missing or invalid Rydoo webhook token",
    "wordsmith": "Missing Wordsmith webhook signature",
    "workramp": "Missing or invalid WorkRamp webhook token",
}

#: The same on the URL of one assignment.
REFUSED_ON_AN_ASSIGNMENT_URL = {"learnworlds": "Missing or invalid LearnWorlds webhook signature"}


class _ClaimedError(Exception):
    """The delivery passed its checks and reached the dedup cache."""


@pytest.fixture
def deliver(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Awaitable[None]]:
    """Post ``{}`` to a URL of an integration of *provider*, configured with nothing."""

    async def _claim(*_args: object, **_kwargs: object) -> None:
        raise _ClaimedError

    async def _unlimited(*_args: object, **_kwargs: object) -> None:
        return None

    async def _body() -> dict[str, object]:
        return {"type": "http.request", "body": b"{}"}

    async def _deliver(provider: str, *, assignment: bool = False) -> None:
        integration = SimpleNamespace(
            id=uuid.uuid4(), provider=provider, extra_config_enc=None, client_secret_enc=None, auth_type="api_key"
        )
        monkeypatch.setattr(webhooks, "async_session", lambda: _Session(integration))
        monkeypatch.setattr("app.core.database.async_session", lambda: _Session(integration))
        monkeypatch.setattr(webhooks, "_claim_webhook_dedup_slot", _claim)
        monkeypatch.setattr(webhooks, "enforce_rate_limit", _unlimited)
        request = Request({**_request().scope, "server": ("xtm.example", 443), "scheme": "https"}, _body)
        if assignment:
            await webhooks.receive_assignment_webhook(str(integration.id), str(uuid.uuid4()), request)
        else:
            await webhooks.receive_integration_webhook(str(integration.id), request)

    return _deliver


@pytest.mark.parametrize(("provider", "detail"), REFUSED_WITHOUT_A_SECRET.items())
async def test_an_unproven_delivery_is_refused_before_the_dedup_cache_is_read(
    deliver: Callable[..., Awaitable[None]], provider: str, detail: str
) -> None:
    with pytest.raises(HTTPException) as refused:
        await deliver(provider)
    assert (refused.value.status_code, refused.value.detail) == (401, detail)


@pytest.mark.parametrize("provider", ["github", "hubspot", "slack", "opencti", "openaev", "perk", "not_a_provider"])
async def test_a_provider_without_a_gate_of_its_own_is_accepted_while_no_secret_is_set(
    deliver: Callable[..., Awaitable[None]], provider: str
) -> None:
    with pytest.raises(_ClaimedError):
        await deliver(provider)


@pytest.mark.parametrize("provider", [*REFUSED_WITHOUT_A_SECRET, "github", "hubspot", "not_a_provider"])
async def test_the_gate_of_the_url_of_an_assignment(deliver: Callable[..., Awaitable[None]], provider: str) -> None:
    detail = REFUSED_ON_AN_ASSIGNMENT_URL.get(provider)
    if detail is None:
        with pytest.raises(_ClaimedError):
            await deliver(provider, assignment=True)
        return
    with pytest.raises(HTTPException) as refused:
        await deliver(provider, assignment=True)
    assert (refused.value.status_code, refused.value.detail) == (401, detail)


@pytest.mark.parametrize("provider", ["github", "slack", "not_a_provider"])
def test_only_a_provider_with_installations_reads_them(monkeypatch: pytest.MonkeyPatch, provider: str) -> None:
    monkeypatch.setattr(webhooks, "decrypt_value", lambda enc: enc)
    ours = provider == "github"
    config = json.dumps({"installations": [{"id": 1}, {"x": 2}], "installation_id": 3})
    assert webhooks._recorded_installations(provider, config) == (frozenset({"1", "3"}) if ours else None)
    assert webhooks._recorded_installations(provider, "null") is None
    assert webhooks._recorded_installations(provider, "{}") is None
    assert webhooks._recorded_installations(provider, None) is None
    for unreadable in ("not json", "[]", '{"installations": 1}'):
        assert webhooks._recorded_installations(provider, unreadable) == (frozenset() if ours else None)
    assert webhooks._event_installation_id(provider, {"installation": {"id": 9}}) == ("9" if ours else None)
    assert webhooks._event_installation_id(provider, {"installation": 9}) is None
    assert webhooks._event_installation_id(provider, None) is None
