"""What each provider declares for the event triggers (``integrations/poll_adapter.py``), pinned."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.core.security import encrypt_value
from app.integrations.poll_adapter import exclusive_event_filter, poll_adapter, poll_adapters
from app.integrations.providers import docusign
from app.services import event_poller, integration_tools, trigger_provisioning
from app.services.integration_event_filters import event_filter_reason, plain_filter_reason

INTERVALS = {
    **dict.fromkeys(
        [
            "comment_created",
            "control_validation_ingested",
            "finding_score_changed",
            "issue_assigned",
            "issue_created",
            "issue_transitioned",
            "issue_updated",
            "journal_entry_posted",
            "payment_registered",
            "risk_register_changed",
            "risk_scenario_recomputed",
            "todo_task_changed",
            "vendor_bill_created",
        ],
        60,
    ),
    **dict.fromkeys(
        [
            "accounting_period_changed",
            "calendar_event_changed",
            "customer_invoice_created",
            "customer_invoice_paid",
            "customer_invoice_updated",
            "email_flag_changed",
            "invoice_changed",
            "journal_entry_changed",
            "new_email",
            "new_message",
            "new_slack_message",
            "new_teams_chat_message",
            "new_teams_message",
            "new_teams_reply",
            "payment_changed",
            "supplier_invoice_created",
            "supplier_invoice_updated",
            "transaction_created",
            "transaction_matched",
            "vendor_bill_changed",
        ],
        300,
    ),
    **dict.fromkeys(
        [
            "envelope_completed",
            "envelope_declined",
            "envelope_voided",
            "payout_resolved",
            "payout_unresolved",
            "payout_updated",
            "quote_draft",
            "quote_pending_approval",
            "quote_primary",
            "quote_published",
            "quote_ready",
            "quote_recalled",
            "quote_rejected",
            "quote_unpublished",
            "quote_won",
            "recipient_completed",
        ],
        900,
    ),
}

#: The events a poll reads, per provider.
POLLED = {
    "dealhub": "quote_draft quote_pending_approval quote_published quote_ready quote_recalled quote_rejected quote_won",
    "docusign": "envelope_completed envelope_declined envelope_voided recipient_completed",
    "google": "new_email",
    "jira": "comment_created issue_assigned issue_created issue_transitioned issue_updated",
    "microsoft": "calendar_event_changed email_flag_changed new_email new_teams_chat_message new_teams_message "
    "new_teams_reply todo_task_changed",
    "netsuite": "accounting_period_changed invoice_changed journal_entry_changed payment_changed vendor_bill_changed",
    "odoo": "journal_entry_posted payment_registered vendor_bill_created",
    "opencrq": "control_validation_ingested finding_score_changed risk_register_changed risk_scenario_recomputed",
    "pennylane": "customer_invoice_created customer_invoice_paid customer_invoice_updated supplier_invoice_created "
    "supplier_invoice_updated transaction_created transaction_matched",
    "quotapath": "payout_resolved payout_unresolved payout_updated",
    "slack": "new_slack_message",
}


def test_how_often_each_event_is_polled():
    assert dict(event_poller.POLL_INTERVALS) == INTERVALS


def test_no_two_providers_ask_for_another_interval_of_one_event():
    for _provider, adapter in poll_adapters():
        assert all(INTERVALS[event] == seconds for event, seconds in adapter.intervals.items())


def test_which_events_each_provider_polls():
    polled = {provider: " ".join(sorted(adapter.polls)) for provider, adapter in poll_adapters() if adapter.polls}
    assert polled == POLLED


@pytest.mark.parametrize(
    ("provider", "event"),
    [("google", "new_teams_message"), ("slack", "new_email"), ("github", "push"), ("", "new_email"), ("nope", "x")],
)
async def test_an_event_its_provider_does_not_poll_reads_nothing(provider, event):
    assert await event_poller._poll_provider(provider, event, "token", None, None, "seen") == []


@pytest.mark.parametrize(
    ("event", "payload", "filter_config", "reason"),
    [
        # These events are filtered on their own keys whatever provider the payload names.
        ("new_teams_message", {"team_id": "t", "channel_id": "c"}, {"channels": ["t:x"]}, "channel is not in channels"),
        ("new_teams_message", {"provider": "nope"}, {"severity": "high"}, None),
        ("new_teams_chat_message", {"chat_id": "a"}, {"chat_ids": ["b"]}, "chat is not in chat_ids"),
        ("envelope_voided", {"envelope_id": "1"}, {"envelope_ids": ["2"]}, "envelope is not in envelope_ids"),
        (
            "calendar_event_changed",
            {"change_kind": "created"},
            {"change_kinds": ["updated"]},
            "change kind is not in change_kinds",
        ),
        ("todo_task_changed", {"list_name": "A"}, {"lists": ["B"]}, "task list is excluded or not in lists"),
        # The others are, for the provider that sends them only.
        ("issue_created", {"provider": "jira", "project": "A"}, {"severity": "high"}, None),
        ("issue_created", {"project": "A"}, {"severity": "high"}, "the event has no severity"),
        ("issue_created", {"provider": "nope"}, {"severity": "high"}, "the event has no severity"),
        ("push", {"provider": "jira"}, {"severity": "high"}, "the event has no severity"),
        ("push", {"provider": 7}, {"severity": "high"}, "the event has no severity"),
    ],
)
def test_who_filters_an_event(event, payload, filter_config, reason):
    assert event_filter_reason(event, payload, filter_config) == reason


def test_the_events_filtered_on_their_own_keys_are_left_whole():
    """Their filter reads no payload field, so nothing is dropped before the enriched facts are read."""
    exclusive = {event for _provider, adapter in poll_adapters() for event in adapter.exclusive_events}
    assert exclusive == {
        *POLLED["docusign"].split(),
        "calendar_event_changed",
        "new_teams_chat_message",
        "new_teams_message",
        "new_teams_reply",
        "todo_task_changed",
    }
    config = {"enriched.x": 1, "status": "closed"}
    for event in (*exclusive, "new_email", "email_flag_changed"):
        assert plain_filter_reason(event, {}, config) is None
    assert exclusive_event_filter("issue_created") is None
    assert plain_filter_reason("issue_created", {}, config) == "the event has no status"


def _integration(**fields: Any) -> Any:
    return SimpleNamespace(
        **{"id": "i", "extra_config_enc": None, "auth_type": "oauth", "client_id_enc": None, **fields}
    )


async def _credential(provider, holder, integration=None):
    return await event_poller._poll_credential(
        provider, integration or _integration(), holder, db=AsyncMock(), user_id="u"
    )


HOLDER = SimpleNamespace(access_token_enc=encrypt_value("stored"))
NO_TOKEN = SimpleNamespace(access_token_enc=None)


@pytest.mark.parametrize("provider", ["microsoft", "google", "slack", "quotapath", "nope"])
async def test_a_poll_reads_with_the_holders_token(provider):
    assert await _credential(provider, HOLDER) == "stored"
    assert await _credential(provider, NO_TOKEN) is None


@pytest.mark.parametrize(
    ("provider", "token", "credential"),
    [
        *[(p, "site||tok", "site||tok") for p in ("jira", "odoo", "netsuite", "opencrq", "pennylane", "dealhub")],
        *[(p, "tok", None) for p in ("jira", "odoo", "netsuite", "opencrq")],
        *[(p, "tok", "tok") for p in ("pennylane", "dealhub")],
        *[(p, "", None) for p in ("jira", "odoo", "netsuite", "opencrq", "pennylane", "dealhub")],
        *[(p, None, None) for p in ("jira", "pennylane")],
    ],
)
async def test_a_poll_reads_with_the_credential_of_the_tools(monkeypatch, provider, token, credential):
    async def _get_token(_db, integration_id, asked, *, user_id, integ):
        assert (integration_id, asked, user_id, integ.id) == ("i", provider, "u", "i")
        return token

    monkeypatch.setattr(integration_tools, "_get_token", _get_token)
    assert await _credential(provider, HOLDER) == credential


async def test_docusign_reads_with_its_compound_credential():
    assert await _credential("docusign", HOLDER) == docusign.compound_credential("stored", {}, jwt_grant=False)
    assert await _credential("docusign", NO_TOKEN) is None


def test_which_providers_create_their_triggers():
    created = {provider: adapter.provisioner for provider, adapter in poll_adapters() if adapter.provisioner}
    assert created == {
        "jira": "app.services.jira_webhooks",
        "openaev": "app.services.openaev_trigger_provisioning",
        "opencti": "app.services.opencti_trigger_provisioning",
        "wordsmith": "app.services.wordsmith_webhooks",
    }
    for provider in created:
        module = trigger_provisioning._provisioner(provider)
        assert callable(module.maintain) and callable(module.deprovision)
    assert trigger_provisioning._provisioner("microsoft") is None
    assert trigger_provisioning._provisioner("nope") is None


@pytest.mark.parametrize(
    ("provider", "label"), [("opencti", "OpenCTI"), ("openaev", "OpenAEV"), ("opencrq", "OpenCRQ")]
)
def test_the_name_a_poll_that_cannot_run_shows(provider, label):
    assert poll_adapter(provider).label == label
