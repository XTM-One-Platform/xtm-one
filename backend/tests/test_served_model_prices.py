"""Every model the built-in providers serve has a seeded price.

A model with no pricing row runs with a NULL cost, and every cost total
leaves it out (``unpriced_models``). claude-haiku-5-5 and gpt-6.2-sol ran
unpriced for weeks because the seed missed them (#6346). Reads the real seed
file: a model added to a provider without its price fails here.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.services.tracing import cost_calculator, price_loader

_SEED = price_loader.load_model_prices_payload(price_loader.MODEL_PRICES_PATH)

# The chat models the built-in providers offer by name: the OpenAI
# list_models fallback, the model_capabilities tables and the Anthropic family.
_SERVED = [
    "claude-haiku-5-5",
    "claude-sonnet-5-5",
    "claude-opus-5-5",
    "claude-haiku-4-5-20251001",
    "gpt-6.2-sol",
    "gpt-6.2-astra",
    "gpt-6.1-sol",
    "gpt-6-astra",
    "gpt-6-sol",
    "gpt-6-luna",
    "gpt-5.6",
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-5.6-luna",
    "gpt-4o",
    "gpt-4o-mini",
]


def _matching(model_id: str) -> list:
    rows = [SimpleNamespace(**item.model_dump(), is_custom=False) for item in _SEED.prices]
    return [row for row in rows if cost_calculator._match_price([row], model_id) is not None]


@pytest.mark.parametrize("model_id", _SERVED)
def test_a_served_model_has_a_seeded_price(model_id):
    rows = [row for row in _matching(model_id) if row.provider in ("anthropic", "openai")]
    assert cost_calculator._match_price(rows, model_id) is not None, model_id


@pytest.mark.parametrize(
    ("model_id", "prices"),
    [
        # Anthropic list price, prompts up to 100k tokens: $0.10 in, $0.50 out,
        # $0.01 cache read, $0.125 five-minute cache write.
        ("claude-haiku-5-5", ("0.1", "0.5", "0.01", "0.125")),
        ("gpt-6.2-sol", ("2.0", "10.0", "0.1", "2.5")),
        ("gpt-6.2-sol-2026-11-12", ("2.0", "10.0", "0.1", "2.5")),
        ("gpt-6.2-astra", ("8.0", "40.0", "0.4", "10.0")),
    ],
)
def test_the_new_models_are_priced_at_their_list_price(model_id, prices):
    (row,) = [row for row in _matching(model_id) if row.provider in ("anthropic", "openai")]
    assert (
        row.input_price_per_1m,
        row.output_price_per_1m,
        row.cache_read_price_per_1m,
        row.cache_write_price_per_1m,
    ) == tuple(Decimal(value) for value in prices)
    # Dated before their first traces, so a reprice from the seed fills them.
    assert row.effective_from is not None and row.effective_from.isoformat() <= "2026-10-26"
