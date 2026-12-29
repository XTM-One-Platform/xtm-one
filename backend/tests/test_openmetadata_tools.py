# SPDX-License-Identifier: Apache-2.0

"""OpenMetadata tools: metadata only, and failures that read as failures."""

from typing import Any

import httpx
import pytest

from app.integrations.providers import openmetadata
from app.tools.base import CallableToolExecutor

_SECRET = "value-that-must-not-leak"
_TABLE = {
    "fullyQualifiedName": "svc.db.analytics.orders",
    "description": "One row per order",
    "owners": [{"name": "data-team"}],
    "tags": [{"tagFQN": "Tier.Tier1"}],
    "columns": [{"name": "email", "dataType": "VARCHAR", "profile": {"min": _SECRET}}],
    "dataModel": {"rawSql": "select 1"},
    "sampleData": {"rows": [[_SECRET]]},
    "tableQueries": [{"query": _SECRET}],
}


def _run(monkeypatch: pytest.MonkeyPatch, handler) -> CallableToolExecutor:
    monkeypatch.setattr(
        openmetadata,
        "egress_client",
        lambda **_kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    executor = CallableToolExecutor()
    openmetadata.build_tools("https://om.example.com||tok", executor)
    return executor


async def _call(executor: CallableToolExecutor, name: str, **kwargs: Any) -> str:
    return await executor._handlers[name](**kwargs)


async def test_table_answer_holds_no_data_value(monkeypatch):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_TABLE)

    executor = _run(monkeypatch, handler)
    answer = await _call(executor, "get_openmetadata_table", table_fqn="svc.db.analytics.orders", include_sql=True)

    assert _SECRET not in answer
    assert "select 1" in answer and "email (VARCHAR)" in answer
    assert seen[0].headers["Authorization"] == "Bearer tok"
    fields = seen[0].url.params["fields"]
    assert not {"sampleData", "profile", "tableProfile", "tableQueries"} & set(fields.split(","))


async def test_no_result_is_not_reported_as_absent_data(monkeypatch):
    executor = _run(monkeypatch, lambda _request: httpx.Response(200, json={"hits": {"hits": []}}))

    answer = await _call(executor, "search_openmetadata_tables", query="churn")

    assert "does not prove the data is absent" in answer


async def test_lineage_names_both_ends(monkeypatch):
    lineage = {
        "entity": {"id": "1", "type": "table", "fullyQualifiedName": "svc.db.landing.raw_orders"},
        "nodes": [{"id": "2", "type": "table", "fullyQualifiedName": "svc.db.analytics.orders"}],
        "downstreamEdges": [{"fromEntity": "1", "toEntity": "2", "lineageDetails": {"sqlQuery": _SECRET}}],
    }
    executor = _run(monkeypatch, lambda _request: httpx.Response(200, json=lineage))

    answer = await _call(executor, "get_openmetadata_lineage", table_fqn="svc.db.landing.raw_orders")

    assert "svc.db.landing.raw_orders (table) -> svc.db.analytics.orders (table)" in answer
    assert _SECRET not in answer


async def test_refusal_starts_with_error(monkeypatch):
    executor = _run(monkeypatch, lambda _request: httpx.Response(403, json={"message": "denied"}))

    answer = await _call(executor, "get_openmetadata_table", table_fqn="svc.db.s.t")

    assert answer.startswith("Error")


async def test_words_are_searched_one_by_one_when_together_they_match_nothing(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        hits = [{"_source": _TABLE}] if request.url.params["q"] == "orders" else []
        return httpx.Response(200, json={"hits": {"hits": hits}})

    executor = _run(monkeypatch, handler)

    answer = await _call(executor, "search_openmetadata_tables", query="sales revenue orders")

    assert "match some of them" in answer and "svc.db.analytics.orders" in answer


async def test_sensitive_listing_says_untagged_tables_are_not_covered(monkeypatch):
    table = {**_TABLE, "columns": [{"name": "email", "tags": [{"tagFQN": "PII.Sensitive"}]}]}
    executor = _run(monkeypatch, lambda _request: httpx.Response(200, json={"hits": {"hits": [{"_source": table}]}}))

    answer = await _call(executor, "list_openmetadata_sensitive_tables")

    assert "tagged columns: email" in answer and "untagged table may still hold personal data" in answer


async def test_quality_answer_drops_result_messages(monkeypatch):
    case = {
        "name": "email_is_unique",
        "parameterValues": [{"value": _SECRET}],
        "testCaseResult": {"testCaseStatus": "Failed", "result": _SECRET},
    }
    executor = _run(monkeypatch, lambda _request: httpx.Response(200, json={"data": [case]}))

    answer = await _call(executor, "get_openmetadata_data_quality", table_fqn="svc.db.s.t")

    assert "Failed: email_is_unique" in answer and _SECRET not in answer


async def test_table_answer_says_when_its_sql_was_not_read(monkeypatch):
    executor = _run(monkeypatch, lambda _request: httpx.Response(200, json=_TABLE))

    answer = await _call(executor, "get_openmetadata_table", table_fqn="svc.db.analytics.orders")

    assert "call again with include_sql=true" in answer and "select 1" not in answer


@pytest.mark.parametrize(
    ("mode", "available"),
    [("copilot", True), ("dev", True), ("xtm_one", False), ("ai_disabled", False)],
)
def test_openmetadata_is_offered_in_the_internal_modes_only(monkeypatch, mode, available):
    from app.api.v1.integration_catalog import is_provider_available
    from app.core.config import settings

    monkeypatch.setattr(settings, "platform_mode", mode)

    assert is_provider_available("openmetadata") is available
    assert is_provider_available("metabase") is True
