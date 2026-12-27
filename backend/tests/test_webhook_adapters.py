"""What each provider's webhook adapter answers the generic layers (invariant 18)."""

from __future__ import annotations

import pytest

from app.api.v1.activity import _integration_named_by
from app.integrations.webhook_adapter import webhook_adapter, webhook_adapters
from app.services import assignment_dispatch, event_coalescing, event_run_dedup, webhook_refusals


def _pushed(provider: str) -> dict[str, str]:
    return {"type": "webhook", "provider": provider, "integration_id": "i-1"}


def _group(*resource_ids: object) -> dict[str, object]:
    return {
        "_openaev_event": {"event_type": "simulation_finished"},
        "content": [{"events": [{"resource_id": r} for r in resource_ids]}],
    }


def test_every_adapter_belongs_to_a_known_provider() -> None:
    from app.api.v1.integration_catalog import PROVIDER_CATALOG

    assert {key for key, _ in webhook_adapters()} <= set(PROVIDER_CATALOG)


@pytest.mark.parametrize(
    ("config", "path"),
    [
        ({"provider": "microsoft", "event": "new_email"}, "conversation_id"),
        ({"provider": "microsoft", "event_type": "new_email"}, "conversation_id"),
        ({"provider": "google", "event": "new_email"}, "thread_id"),
        ({"provider": "google", "event": "calendar_event_changed"}, None),
        ({"provider": "github", "event": "new_email"}, None),
        ({"provider": "not_a_provider", "event": "new_email"}, None),
        ({"event": "new_email"}, None),
        ({"provider": "microsoft", "event": "new_email", "ordering_key": ""}, None),
        ({"provider": "microsoft", "event": "new_email", "ordering_key": "subject"}, "subject"),
    ],
)
def test_the_ordering_key_of_a_trigger_that_sets_none_is_its_providers(
    config: dict[str, str], path: str | None
) -> None:
    assert assignment_dispatch.ordering_key_path(config) == path


@pytest.mark.parametrize(
    ("provider", "payload", "key"),
    [
        ("opencti", {"_opencti_event": {"event_type": "create", "stix_id": "s-1"}}, "opencti:i-1:state:s-1"),
        ("opencti", {"_opencti_event": {"event_type": "update", "entity_id": "e-1"}}, "opencti:i-1:state:e-1"),
        ("opencti", {"_opencti_event": {"event_type": "delete", "stix_id": "s-1"}}, "opencti:i-1:delete:s-1"),
        ("opencti", {"_opencti_event": {"stix_id": "s" * 201}}, None),
        ("opencti", {"_openaev_event": {"stix_id": "s-1"}}, None),
        ("openaev", _group("r-1", "r-1"), "openaev:i-1:simulation_finished:r-1"),
        ("openaev", _group("r-1", "r-2"), None),
        ("openaev", _group("r-1", None), None),
        ("openaev", _group(), None),
        ("github", {"_opencti_event": {"stix_id": "s-1"}}, None),
        ("not_a_provider", {"_opencti_event": {"stix_id": "s-1"}}, None),
    ],
)
def test_the_entity_of_a_pushed_delivery_is_read_by_its_provider(
    provider: str, payload: dict[str, object], key: str | None
) -> None:
    assert event_coalescing.pushed_entity_key(_pushed(provider), payload) == key


@pytest.mark.parametrize("provider", ["google", "github", "slack", "not_a_provider", ""])
def test_only_a_provider_that_declares_it_deduplicates_its_mails(provider: str) -> None:
    payload = {"internet_message_id": "<m@example.org>"}
    context = {"type": "integration_event", "event": "new_email"}
    assert event_run_dedup.event_dedup_key({**context, "provider": "microsoft"}, payload)
    assert event_run_dedup.event_dedup_key({**context, "provider": provider}, payload) is None


def test_the_headers_a_refusal_names_are_the_shared_ones_and_the_providers() -> None:
    known = [
        "authorization",
        "x-hub-signature-256",
        "x-opencti-token",
        "x-signature",
        "x-slack-signature",
        "x-webhook-secret",
        "x-webhook-token",
    ]
    assert webhook_refusals.auth_header_names([*(name.upper() for name in known), "Cookie", "X-Other"]) == known


@pytest.mark.parametrize("provider", ["not_a_provider", "", None, "__init__", "../slack"])
def test_a_provider_without_an_adapter_gets_the_shared_rules(provider: str | None) -> None:
    adapter = webhook_adapter(provider)
    assert adapter.refusal_headers == ()
    assert adapter.pushed_entity is None
    assert not adapter.ordering_keys
    assert not adapter.dedup_kinds


@pytest.mark.parametrize(
    ("tool", "named"),
    [
        ("get_github_issue", "github"),
        ("send_teams_message", "teams"),
        ("search_notion", "notion"),
        ("list_hubspot_teams", "hubspot"),
        ("create_flow", None),
        ("do_something", None),
    ],
)
def test_a_call_recorded_without_its_source_is_named_by_its_tool(tool: str, named: str | None) -> None:
    assert _integration_named_by(tool) == named
