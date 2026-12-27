"""What an integration's catalog entry decides: the scopes it asks for, and whether an assignment gets its own URL."""

from __future__ import annotations

import json

import pytest

from app.api.v1.assignments import _has_assignment_webhook
from app.api.v1.integration_catalog import PROVIDER_CATALOG
from app.core.security import encrypt_value
from app.integrations.granted_scopes import requested_scopes


def _stored(extra: dict) -> str:
    return encrypt_value(json.dumps(extra))


@pytest.mark.parametrize(
    "extra", [None, {}, {"account_type": "personal"}, {"account_type": "page"}, {"account_type": "x"}]
)
def test_the_scopes_follow_the_account_chosen_on_the_integration(extra):
    entry = PROVIDER_CATALOG["linkedin"]
    stored = _stored(extra) if extra is not None else None
    expected = entry["scopes_page"] if extra == {"account_type": "page"} else entry["scopes_personal"]
    assert requested_scopes(entry, stored) == expected


def test_an_unreadable_choice_asks_for_the_default_scopes():
    entry = PROVIDER_CATALOG["linkedin"]
    assert requested_scopes(entry, "not encrypted") == entry["scopes_personal"]


def test_every_other_entry_asks_for_its_scopes():
    page = _stored({"account_type": "page"})
    for provider, entry in PROVIDER_CATALOG.items():
        if provider != "linkedin":
            assert requested_scopes(entry, page) == (entry.get("scopes") or None), provider


def test_which_providers_deliver_to_an_assignments_own_url():
    assert {provider for provider in PROVIDER_CATALOG if _has_assignment_webhook(provider)} == {
        "aikido",
        "airwallex",
        "github",
        "hubspot",
        "learnworlds",
        "openaev",
        "opencti",
        "perk",
        "spendesk",
    }
    assert not _has_assignment_webhook("") and not _has_assignment_webhook(["github"])
