# SPDX-License-Identifier: Apache-2.0

"""What the webhook calls page is told: a reason it can translate, and an outage it can show."""

import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.deps import require_admin
from app.api.v1 import webhook_calls
from app.core.database import get_db
from app.services import webhook_call_store, webhook_call_views, webhook_deliveries

LABELS = Path(__file__).parents[2] / "frontend" / "src" / "lib" / "webhook-calls.ts"


def test_every_reason_has_its_sentence_on_the_page() -> None:
    """A code the page does not know would show as it is."""
    table = LABELS.read_text().split("WEBHOOK_REASON_LABELS = {", 1)[1].split("} as const", 1)[0]
    assert set(re.findall(r"^  (\w+):", table, re.MULTILINE)) == set(webhook_deliveries.REASON_CODES)


@pytest.mark.parametrize(
    ("provider", "name"),
    [("googlechat", "Google Chat"), ("teams", "Microsoft Teams"), ("google_gmail", "Gmail"), ("github", "GitHub")],
)
def test_a_provider_is_named_as_the_product_is(provider: str, name: str) -> None:
    assert webhook_call_views.provider_name(provider) == name


def test_calls_that_cannot_be_read_answer_a_code(monkeypatch: pytest.MonkeyPatch) -> None:
    """The page reads a 503 without a code as the platform being down, and retries for minutes without a word."""

    async def _down(*_args: object, **_kwargs: object) -> None:
        raise webhook_call_store.CallsUnavailableError("down")

    monkeypatch.setattr(webhook_call_views, "read", _down)
    application = FastAPI()
    application.include_router(webhook_calls.router, prefix="/calls")
    application.dependency_overrides[require_admin] = lambda: None
    application.dependency_overrides[get_db] = lambda: None
    answer = TestClient(application).get("/calls")
    assert answer.status_code == 503
    assert answer.json()["detail"]["code"] == "webhook_calls_unavailable"
