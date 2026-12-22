"""An authorization denial is not a platform error (#4465, #6447).

OpenCTI writes a denial (403 FORBIDDEN_ACCESS) with ``event_scope`` ``unauthorized`` and
``event_status`` ``error``, and refuses ``event_status`` as a filter key from 7.261215.0. The
fake below holds both, so the counts and lists are the ones a real platform answers.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.integrations.providers.opencti import audit, build_tools, health_reads
from app.services.health.check_reports import module_playbook
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.opencti.io||test-token"


def _entry(scope: str, status: str | None) -> dict[str, Any]:
    return {"event_type": "read", "event_scope": scope, "event_status": status}


DENIAL = _entry("unauthorized", "error")
ERROR = _entry("login", "error")
SUCCESS = _entry("read", "success")
#: A knowledge history entry: stored without a status.
NO_STATUS = _entry("create", None)


def _keeps(group: dict[str, Any] | None, entry: dict[str, Any]) -> bool:
    if not group:
        return True
    checks = [_keeps(sub, entry) for sub in group["filterGroups"]]
    for flt in group["filters"]:
        key = flt["key"][0] if isinstance(flt["key"], list) else flt["key"]
        assert key != "event_status", "Incorrect filter keys not filterable"
        if key == "timestamp":
            continue
        checks.append((entry[key] in flt["values"]) == (flt.get("operator", "eq") == "eq"))
    return not checks or (all(checks) if group["mode"] == "and" else any(checks))


class _OpenCTI:
    """The audit roots over *entries*, newest first, as OpenCTI answers them."""

    def __init__(self, entries: list[dict[str, Any]]) -> None:
        self.entries = entries
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, client, base_url, headers, query, variables=None):
        variables = variables or {}
        self.calls.append(variables)
        kept = [e for e in self.entries if _keeps(variables.get("filters"), e)]
        if "auditsDistribution(" in query:
            buckets: dict[str, int] = {}
            for entry in kept:
                label = (entry["event_status"] or "unknown").capitalize()
                buckets[label] = buckets.get(label, 0) + 1
            return {"auditsDistribution": [{"label": k, "value": v} for k, v in buckets.items()]}, None
        if "auditsNumber(" in query:
            return {"auditsNumber": {"count": len(kept), "total": len(kept)}}, None
        start = int(variables.get("after") or 0)
        end = start + variables["first"]
        nodes = [{**e, "event_status": e["event_status"] or "success"} for e in kept[start:end]]
        page = {"hasNextPage": end < len(kept), "endCursor": str(end)}
        return {"audits": {"edges": [{"node": n} for n in nodes], "pageInfo": page}}, None


async def _run(monkeypatch: pytest.MonkeyPatch, fake: _OpenCTI, name: str, arguments: dict[str, Any]) -> str:
    monkeypatch.setattr(audit, "_graphql", fake)
    monkeypatch.setattr(health_reads, "_graphql", fake)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor, scope_headers={}, autonomous=False)
    result = await executor.execute_tool(ToolCall(id="call-activity", name=name, arguments=arguments))
    assert not result.is_error, result.content
    return result.content


async def _activity(monkeypatch: pytest.MonkeyPatch, fake: _OpenCTI, **arguments: object) -> str:
    return await _run(monkeypatch, fake, "query_opencti_activity", {"stream": "Activity", **arguments})


async def test_the_list_prints_and_tallies_a_denial_as_unauthorized(monkeypatch: pytest.MonkeyPatch) -> None:
    out = await _activity(monkeypatch, _OpenCTI([DENIAL] * 10 + [ERROR]))

    assert "by outcome: error 1, unauthorized 10" in out
    assert out.count("[unauthorized]") == 10
    assert out.count("[error]") == 1


@pytest.mark.parametrize(
    ("status", "count"),
    [("error", 6), ("unauthorized", 10), ("success", 5)],
)
async def test_each_outcome_is_counted_apart(monkeypatch: pytest.MonkeyPatch, status: str, count: int) -> None:
    fake = _OpenCTI([DENIAL] * 10 + [ERROR] * 6 + [SUCCESS] * 3 + [NO_STATUS] * 2)

    counted = await _activity(monkeypatch, fake, mode="count", event_status=status)
    listed = await _activity(monkeypatch, fake, event_status=status)

    assert f"audit count: {count} in period" in counted
    assert f"({count}; by outcome: {status} {count}):" in listed


async def test_ten_denials_and_no_error_leave_the_error_count_at_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenCTI([DENIAL] * 10)

    assert "audit count: 0 in period" in await _activity(monkeypatch, fake, mode="count", event_status="error")
    assert "audit count: 10 in period" in await _activity(monkeypatch, fake, mode="count", event_status="unauthorized")
    listed = await _activity(monkeypatch, fake, event_status="error")
    assert listed == "No Activity audit entries found for the given criteria."
    assert "(0 in 7 days)" in await _run(monkeypatch, fake, "get_opencti_error_rate", {})


async def test_the_status_narrows_the_caller_group(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenCTI([ERROR, _entry("export", "error"), DENIAL, SUCCESS])
    caller = {"mode": "or", "filters": [{"key": "event_scope", "values": ["login", "unauthorized"]}]}

    out = await _activity(monkeypatch, fake, mode="count", event_status="error", filters=json.dumps(caller))

    assert "audit count: 1 in period" in out
    assert fake.calls[-1]["filters"]["mode"] == "and"
    assert fake.calls[-1]["filters"]["filterGroups"][0]["mode"] == "or"


async def test_a_match_past_the_first_page_is_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenCTI([SUCCESS] * 450 + [ERROR] * 2)

    out = await _activity(monkeypatch, fake, event_status="error")

    assert "(2; by outcome: error 2):" in out
    assert "cut" not in out.lower()
    assert [call["after"] for call in fake.calls] == [None, "200", "400"]


async def test_a_read_that_reaches_its_bound_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenCTI([SUCCESS] * 2500 + [ERROR])

    out = await _activity(monkeypatch, fake, event_status="error")

    assert out.startswith("Read cut: only the newest 2000 entries of the period were checked")
    assert len(fake.calls) == 10


@pytest.mark.parametrize(("matches", "cut"), [(3, False), (4, True)])
async def test_a_list_cut_at_its_limit_says_so(monkeypatch: pytest.MonkeyPatch, matches: int, cut: bool) -> None:
    out = await _activity(monkeypatch, _OpenCTI([ERROR] * matches), event_status="error", limit=3)

    assert "(3; by outcome: error 3):" in out
    assert ("Cut at the newest 3 entries" in out) is cut


async def test_an_unknown_status_is_refused_before_any_call(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenCTI([])

    out = await _activity(monkeypatch, fake, event_status="forbidden")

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
    # The tool reads History unless told otherwise, and History holds no error.
    assert "`Activity` stream" in opencti
    # A denial is told by its scope: OpenCTI writes its status as error.
    assert "`event_scope` is `unauthorized`" in module_playbook("opencti")
