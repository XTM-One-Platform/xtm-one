"""xtm-one #5920: the OpenCTI feed reads say the ingestion health, so a failing feed never reads healthy.

``list_opencti_feed_states`` and ``manage_opencti_ingestion`` (``list``, ``get``)
read ``ingestionHealth``, ``last_execution_status`` and, for ``get``, the newest
error lines of ``ingestionLogs``; an OpenCTI without those fields still answers.
"""

from __future__ import annotations

from typing import Any

import pytest

import app.integrations.providers.opencti.ingestion as ingestion_mod
import app.integrations.providers.opencti.knowledge as knowledge_mod
import app.integrations.providers.opencti.markings as markings_mod
from app.integrations.providers.opencti import build_tools, feed_health, health_reads
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.opencti.io||test-token"

CRITICAL = {
    "id": "rss-1",
    "name": "Broken feed",
    "uri": "https://example.test/rss",
    "ingestion_running": True,
    "last_execution_date": "2026-12-16T12:00:00Z",
    "last_execution_status": "error",
    "ingestionHealth": {
        "status": "critical",
        "status_since": "2026-12-16T11:00:00Z",
        "healthChecks": [
            {
                "health_check_code": "feed_execution_failed",
                "health_check_message": "Feed execution failed",
                "health_check_metadata": None,
                "health_check_severity": "blocking",
            }
        ],
    },
    "ingestionLogs": [
        {"timestamp": "2026-12-16T11:00:00Z", "level": "error", "message": "older failure"},
        {"timestamp": "2026-12-16T12:00:00Z", "level": "error", "message": "RSS parser rejected the source"},
        {"timestamp": "2026-12-16T12:00:01Z", "level": "info", "message": "run ended"},
    ],
}
STOPPED = {
    "id": "rss-2",
    "name": "Paused feed",
    "uri": "https://example.test/paused",
    "ingestion_running": False,
    "ingestionHealth": None,
}


class _Fake:
    """``_graphql`` stand-in; *legacy* answers a field error on any health field, as an older OpenCTI."""

    def __init__(self, nodes: list[dict[str, Any]], *, legacy: bool = False) -> None:
        self.nodes = nodes
        self.legacy = legacy
        self.queries: list[str] = []

    async def __call__(self, client, base_url, headers, query, variables=None):
        self.queries.append(query)
        if self.legacy and "ingestionHealth" in query:
            return {}, 'GraphQL error: Cannot query field "ingestionHealth" on type "IngestionRss".'
        strip = ("ingestionHealth", "last_execution_status", "ingestionLogs") if self.legacy else ()
        nodes = [{k: v for k, v in n.items() if k not in strip} for n in self.nodes]
        if "ingestionRsss(" in query:
            return {"ingestionRsss": {"edges": [{"node": n} for n in nodes]}}, None
        if "ingestionRss(id" in query:
            return {"ingestionRss": nodes[0] if nodes else None}, None
        return {}, None


async def _feed_states(monkeypatch, fake) -> str:
    monkeypatch.setattr(health_reads, "_graphql", fake)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(ToolCall(id="c", name="list_opencti_feed_states", arguments={}))
    assert not result.is_error, result.content
    return result.content


async def _ingestion(monkeypatch, fake, arguments) -> str:
    for module in (ingestion_mod, markings_mod, knowledge_mod):
        monkeypatch.setattr(module, "_graphql", fake)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor, scope_headers={})
    result = await executor.execute_tool(ToolCall(id="c", name="manage_opencti_ingestion", arguments=arguments))
    assert not result.is_error, result.content
    return result.content


async def test_feed_states_name_a_critical_feed_with_its_cause(monkeypatch):
    out = await _feed_states(monkeypatch, _Fake([CRITICAL, STOPPED]))
    assert "Feeds critical: 1, degraded: 0." in out
    assert "rss Broken feed [running], health critical since 2026-12-16T11:00:00Z" in out
    assert "Feed execution failed (blocking)" in out
    assert "last run 2026-12-16T12:00:00Z (error)" in out
    assert "rss Paused feed [stopped], health: none (stopped)" in out
    assert "UNTRUSTED" in out


async def test_feed_states_fall_back_on_an_opencti_without_health(monkeypatch):
    fake = _Fake([CRITICAL], legacy=True)
    out = await _feed_states(monkeypatch, fake)
    assert "rss Broken feed [running], health: not reported by this OpenCTI" in out
    assert any("ingestionHealth" not in q and "ingestionRsss(" in q for q in fake.queries)


async def test_ingestion_get_prints_health_status_and_newest_error(monkeypatch):
    out = await _ingestion(monkeypatch, _Fake([CRITICAL]), {"action": "get", "feed_type": "rss", "feed_id": "rss-1"})
    assert "health critical since 2026-12-16T11:00:00Z: Feed execution failed (blocking)" in out
    assert "last execution status: error" in out
    assert "RSS parser rejected the source" in out
    lines = out.splitlines()
    newest = next(i for i, line in enumerate(lines) if "RSS parser rejected" in line)
    older = next(i for i, line in enumerate(lines) if "older failure" in line)
    assert newest < older
    assert "run ended" not in out


async def test_ingestion_get_of_a_stopped_feed_says_no_health(monkeypatch):
    out = await _ingestion(monkeypatch, _Fake([STOPPED]), {"action": "get", "feed_type": "rss", "feed_id": "rss-2"})
    assert "health: none (stopped)" in out


async def test_ingestion_get_falls_back_without_health_fields(monkeypatch):
    fake = _Fake([CRITICAL], legacy=True)
    out = await _ingestion(monkeypatch, fake, {"action": "get", "feed_type": "rss", "feed_id": "rss-1"})
    assert "rss feed 'Broken feed'" in out
    assert "health: not reported by this OpenCTI" in out
    assert len(fake.queries) == 2


async def test_ingestion_list_heads_with_alerts_and_names_health(monkeypatch):
    out = await _ingestion(monkeypatch, _Fake([CRITICAL, STOPPED]), {"action": "list", "feed_type": "rss"})
    assert "Feeds critical: 1, degraded: 0." in out
    assert "Broken feed [running], health critical since 2026-12-16T11:00:00Z: Feed execution failed" in out
    assert "Paused feed [stopped], health: none (stopped)" in out


async def test_ingestion_list_falls_back_without_health_fields(monkeypatch):
    out = await _ingestion(monkeypatch, _Fake([CRITICAL], legacy=True), {"action": "list", "feed_type": "rss"})
    assert "Feed health: not reported by this OpenCTI." in out
    assert "Broken feed [running], health: not reported by this OpenCTI" in out


@pytest.mark.parametrize(
    ("message", "metadata", "expected"),
    [
        (
            "Missing capability {capability}",
            {"capability": "KNOWLEDGE_KNUPDATE"},
            "Missing capability KNOWLEDGE_KNUPDATE",
        ),
        ("Missing {what}", None, "Missing {what}"),
    ],
)
def test_check_message_fills_placeholders_from_metadata(message, metadata, expected):
    node = {
        "ingestion_running": True,
        "ingestionHealth": {
            "status": "degraded",
            "status_since": "2026-12-16T10:00:00Z",
            "healthChecks": [
                {
                    "health_check_message": message,
                    "health_check_metadata": metadata,
                    "health_check_severity": "advisory",
                }
            ],
        },
    }
    assert feed_health.check_messages(node) == [f"{expected} (advisory)"]


def test_a_running_feed_without_health_yet_is_not_called_stopped():
    assert feed_health.health_text({"ingestion_running": True, "ingestionHealth": None}) == "health: not computed yet"


def test_health_field_queries_stay_reads():
    for root in health_reads._FEED_ROOTS.values():
        for health in (True, False):
            query = health_reads._feed_query(root, health=health)
            assert query.startswith("query ") and "mutation" not in query
            assert ("ingestionHealth" in query) is health
