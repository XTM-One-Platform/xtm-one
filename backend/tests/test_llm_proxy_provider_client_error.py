"""Which provider 4xx the LLM proxy relays to its caller.

The platform's own provider account (its key, its credits) is never the
caller's to see: 401, 402 and 403, and a 400 naming an exhausted account,
fall through to the generic error.
"""

from __future__ import annotations

import pytest

from app.api.v1.llm_proxy import _provider_client_error


class _ProviderError(Exception):
    def __init__(self, status_code: int, message: str = "") -> None:
        super().__init__(f"Error code: {status_code}{message}")
        self.status_code = status_code
        self.body = {"error": {"message": "the provider's own words"}}


@pytest.mark.parametrize("status", [401, 402, 403])
def test_the_platforms_provider_account_is_not_relayed(status):
    assert _provider_client_error(_ProviderError(status)) is None


@pytest.mark.parametrize("status", [400, 404, 422])
def test_a_refused_request_is_relayed_with_the_providers_message(status):
    relayed = _provider_client_error(_ProviderError(status))

    assert relayed is not None
    assert (relayed.status_code, relayed.detail) == (status, "the provider's own words")


def test_an_out_of_credit_400_is_not_relayed():
    refusal = _ProviderError(400, " - invalid_request_error: Your credit balance is too low")
    assert _provider_client_error(refusal) is None
