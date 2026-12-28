"""The A2A mechanisms (``a2a/mechanisms.py``): what each provider key answers, pinned."""

from __future__ import annotations

import uuid

import pytest

from app.a2a import providers
from app.a2a.client import registration
from app.models.a2a import DIRECTION_INBOUND, DIRECTION_OUTBOUND

INTEGRATION_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")


def test_every_mechanism_can_expose_an_agent():
    assert set(providers.A2A_PROVIDERS) == {"oauth_a2a", "entra_a2a", "google_a2a"}
    assert set(providers.ALL_A2A_PROVIDERS) == {"oauth_a2a", "entra_a2a", "google_a2a"}


@pytest.mark.parametrize(("provider", "prefix"), [("entra_a2a", "a2a-entra-"), ("google_a2a", "a2a-google-")])
def test_a_federated_partner_keeps_its_stored_client_id(provider, prefix):
    client_id = providers.partner_client_id(INTEGRATION_ID, provider)
    assert client_id == f"{prefix}{INTEGRATION_ID}"
    assert providers.federated_provider(client_id) == provider


def test_the_platform_mints_the_oauth_registration():
    assert set(providers.FEDERATED_A2A_PROVIDERS) == {"entra_a2a", "google_a2a"}
    with pytest.raises(ValueError):
        providers.partner_client_id(INTEGRATION_ID, "oauth_a2a")


def test_which_targets_need_a_credential():
    assert set(registration._CARD_NEEDS_CREDENTIALS) == {"entra_a2a", "google_a2a"}
    assert set(registration._VERIFY_MINTS_CREDENTIALS) == {"oauth_a2a"}


@pytest.mark.parametrize(
    ("provider", "refused"), [("entra_a2a", True), ("google_a2a", True), ("oauth_a2a", False), ("another", False)]
)
def test_an_inbound_config_is_judged_by_its_own_mechanism(provider, refused):
    assert bool(providers.federation_config_problem(provider, DIRECTION_INBOUND, {})) is refused
    assert providers.federation_config_problem(provider, DIRECTION_OUTBOUND, {}) is None
