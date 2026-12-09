"""An authorization denial is not a platform error (#4465).

``query_opencti_activity`` prints each entry's ``event_status`` and filters on it, and the
``platform_errors`` check of the module checks playbook counts ``error`` entries only: the
``unauthorized`` denials (403 FORBIDDEN_ACCESS) are evidence of a pass, never a finding.
"""

from __future__ import annotations

from app.integrations.providers.opencti import audit, build_tools
from app.services.health.check_reports import module_playbook
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.opencti.io||test-token"


class _RecordingGraphQL:
    def __init__(self, data: dict) -> None:
        self.data = data
        self.calls: list[tuple[str, dict | None]] = []

    async def __call__(self, client, base_url, headers, query, variables=None):
        self.calls.append((query, variables))
        return self.data, None


def _executor() -> CallableToolExecutor:
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor, scope_headers={}, autonomous=False)
    return executor


async def _activity(arguments: dict) -> str:
    result = await _executor().execute_tool(
        ToolCall(id="call-activity", name="query_opencti_activity", arguments=arguments)
    )
    assert not result.is_error, result.content
    return result.content


def _entry(index: int, status: str) -> dict:
    return {
        "node": {
            "id": f"log-{index}",
            "event_type": "read",
            "event_scope": "unauthorized" if status == "unauthorized" else "read",
            "event_status": status,
            "timestamp": f"2026-12-09T08:{index:02d}:00Z",
            "user": {"name": "analyst"},
            "context_data": {"entity_name": "", "entity_type": "Settings", "message": "reads settings"},
        }
    }


async def test_the_list_prints_the_event_status_of_each_entry(monkeypatch) -> None:
    edges = [_entry(i, "unauthorized") for i in range(10)] + [_entry(10, "error")]
    monkeypatch.setattr(audit, "_graphql", _RecordingGraphQL({"audits": {"edges": edges}}))

    out = await _activity({"stream": "Activity", "mode": "list"})

    assert "by event_status: error 1, unauthorized 10" in out
    assert out.count("[unauthorized]") == 10
    assert out.count("[error]") == 1


async def test_ten_denials_and_no_error_leave_the_error_count_at_zero(monkeypatch) -> None:
    fake = _RecordingGraphQL({"audits": {"edges": []}})
    monkeypatch.setattr(audit, "_graphql", fake)

    out = await _activity({"stream": "Activity", "mode": "list", "event_status": "error"})

    assert out == "No Activity audit entries found for the given criteria."
    _, variables = fake.calls[-1]
    assert variables["filters"]["mode"] == "and"
    assert {"key": "event_status", "values": ["error"], "operator": "eq"} in variables["filters"]["filters"]


async def test_the_status_filter_narrows_the_caller_group_and_the_count(monkeypatch) -> None:
    fake = _RecordingGraphQL({"auditsNumber": {"count": 6, "total": 6}})
    monkeypatch.setattr(audit, "_graphql", fake)
    caller = '{"mode": "or", "filters": [{"key": "event_type", "values": ["read"]}], "filterGroups": []}'

    out = await _activity({"stream": "Activity", "mode": "count", "event_status": "error", "filters": caller})

    assert "count: 6" in out
    _, variables = fake.calls[-1]
    group = variables["filters"]
    assert group["mode"] == "and"
    assert group["filters"] == [{"key": "event_status", "values": ["error"], "operator": "eq"}]
    assert group["filterGroups"][0]["mode"] == "or"


async def test_an_unknown_status_is_refused_before_any_call(monkeypatch) -> None:
    fake = _RecordingGraphQL({"audits": {"edges": []}})
    monkeypatch.setattr(audit, "_graphql", fake)

    out = await _activity({"stream": "Activity", "event_status": "forbidden"})

    assert out.startswith("event_status must be one of success, error, unauthorized")
    assert fake.calls == []


def test_the_status_is_offered_on_the_tool_schema() -> None:
    tools = build_tools(TOKEN, CallableToolExecutor(), scope_headers={}, autonomous=False)
    schema = next(t for t in tools if t.name == "query_opencti_activity").input_schema
    assert schema["properties"]["event_status"]["enum"] == ["success", "error", "unauthorized"]


def test_the_playbook_counts_errors_only_and_reports_denials_apart() -> None:
    for module in ("opencti", "openaev", "opencrq"):
        playbook = module_playbook(module)
        row = next(line for line in playbook.splitlines() if line.startswith("| `platform_errors` |"))
        assert "denials" in row, module
        # The real error thresholds are unchanged: 6 errors over a mean of 1 still fail.
        assert "at least 5 and over 5 x the mean" in row, module
        rule = next(line for line in playbook.splitlines() if "authorization denial" in line)
        assert "never makes this check warn or fail" in rule
        assert "never recommend widening" in rule
        assert "name the agent, the trace or conversation and the tool" in rule
    opencti = next(line for line in module_playbook("opencti").splitlines() if line.startswith("| `platform_errors` |"))
    assert "`event_status` `error`" in opencti
