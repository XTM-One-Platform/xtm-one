"""Defender XDR custom detection rule tools (Graph beta security/rules/detectionRules).

The Graph calls are recorded through a stub of ``safe_request``: each test checks
the request the tool sends and the answer it gives, including the 403 that names
the CustomDetection permission to grant.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from app.integrations.providers import defender as df
from app.services.tool_classification import infer_tool_type
from app.tools.base import CallableToolExecutor, ToolCall

_RULES = "https://graph.microsoft.com/beta/security/rules/detectionRules"
_NEW_TOOLS = (
    "list_defender_detection_rules",
    "get_defender_detection_rule",
    "create_defender_detection_rule",
    "update_defender_detection_rule",
    "delete_defender_detection_rule",
)
_QUERY = (
    'DeviceProcessEvents | where InitiatingProcessFileName =~ "node.exe" and FileName in~ '
    '("cmd.exe","powershell.exe") | project Timestamp, DeviceId, ReportId'
)
# A query projecting every column the entity mapping tests map (#5649 checks they are projected).
_WIDE_QUERY = (
    "DeviceEvents | project Timestamp, DeviceId, ReportId, DeviceName, AccountObjectId, AccountUpn, "
    "RecipientEmailAddress"
)
_STORED_RULE: dict[str, Any] = {
    "id": "72",
    "displayName": "Node spawns a shell",
    "isEnabled": True,
    "createdBy": "analyst@example.com",
    "createdDateTime": "2026-11-10T08:00:00Z",
    "queryCondition": {"queryText": _QUERY},
    "schedule": {"period": "24H"},
    "detectionAction": {
        "alertTemplate": {
            "title": "Test rule",
            "description": "Node.js spawning a shell",
            "severity": "low",
            "category": "Execution",
            "mitreTechniques": ["T1059"],
            "recommendedActions": None,
            "entityMappings": {"hosts": [{"deviceIdColumn": "DeviceId"}]},
        },
        "responseActions": [],
        "organizationalScope": None,
    },
}


class _Response:
    def __init__(self, status: int, payload: dict[str, Any] | None = None):
        self.status_code = status
        self._payload = payload or {}

    def json(self) -> dict[str, Any]:
        return self._payload


class _Graph:
    """A stub of ``safe_request`` answering from a queue, recording each call."""

    def __init__(self, *answers: tuple[int, dict[str, Any] | None]):
        self.answers = list(answers)
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, _client, method, url, provider, action, **kwargs):
        self.calls.append({"method": method, "url": url, "action": action, **kwargs})
        status, payload = self.answers.pop(0) if self.answers else (200, {})
        resp = _Response(status, payload)
        if status >= 400:
            err = f"Error: {provider} HTTP {status} while trying to {action}."
            return (resp if kwargs.get("expected_statuses") is not None else None), err
        return resp, None


async def _token(*_a, **_k) -> str:
    return "graph-token"


# The ATT&CK tactics of the techniques the tests use (#5679), instead of the live catalogue.
_TECHNIQUE_TACTICS = {
    "T1105": frozenset({"commandandcontrol"}),
    "T1059": frozenset({"execution"}),
    "T1027": frozenset({"defenseevasion"}),
}


async def _catalogue() -> dict[str, frozenset[str]]:
    return _TECHNIQUE_TACTICS


def _executor(monkeypatch: pytest.MonkeyPatch, graph: _Graph | _PagedGraph) -> CallableToolExecutor:
    monkeypatch.setattr(df, "safe_request", graph)
    monkeypatch.setattr(df, "_get_token", _token)
    monkeypatch.setattr(df, "_technique_tactics", _catalogue)
    executor = CallableToolExecutor()
    df.build_tools(token="tenant||client||secret", executor=executor)
    return executor


async def _call(executor: CallableToolExecutor, name: str, **arguments: Any) -> str:
    result = await executor.execute_tool(ToolCall(id="call-1", name=name, arguments=arguments))
    return result.content if isinstance(result.content, str) else str(result.content)


def test_the_five_tools_are_declared_with_read_and_write_access():
    executor = CallableToolExecutor()
    names = {t.name for t in df.build_tools(token="tenant||client||secret", executor=executor)}
    assert set(_NEW_TOOLS) <= names
    assert infer_tool_type("list_defender_detection_rules") == "read"
    assert infer_tool_type("get_defender_detection_rule") == "read"
    for name in ("create_defender_detection_rule", "update_defender_detection_rule", "delete_defender_detection_rule"):
        assert infer_tool_type(name) == "write"


def test_the_existing_tools_are_kept():
    executor = CallableToolExecutor()
    names = [t.name for t in df.build_tools(token="tenant||client||secret", executor=executor)]
    assert len(names) == len(set(names))
    # 49 before #863, plus the three Live Response tools (run script, library, result),
    # plus offboard_defender_machine (#3076), plus tag_defender_machine (#3927),
    # plus get_defender_indicator (#5022).
    assert len([n for n in names if n not in _NEW_TOOLS]) == 55
    assert {"create_defender_indicator", "run_defender_hunting_query"} <= set(names)


class _PagedGraph:
    """A tenant of *total* rules served by pages of 100, each reached by an opaque $skiptoken link.

    links=False is the tenant of #7024: a full page and never a next link, whatever remains. *skip* says what
    it does with $skip there: "honoured" (as read on a live tenant on 2026-12-28), "ignored" or "refused".
    """

    def __init__(
        self,
        total: int,
        *,
        page_size: int = 100,
        fail_on: int = 0,
        next_link: str = "",
        links: bool = True,
        skip: str = "honoured",
        refuse_order: bool = False,
    ):
        self.rules = [{**_STORED_RULE, "id": f"r{i}", "displayName": f"Rule {i}"} for i in range(total)]
        self.page_size, self.fail_on, self.next_link = page_size, fail_on, next_link
        self.send_links, self.skip, self.refuse_order = links, skip, refuse_order
        self.links: dict[str, tuple[int, int, str]] = {}
        self.calls: list[dict[str, Any]] = []
        self.reads: list[str] = []
        self.filters: list[str] = []
        self.orders: list[str] = []

    async def __call__(self, _client, method, url, provider, action, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        if url.endswith("/runHuntingQuery"):
            return _Response(200, {}), None
        if method == "post":
            return None, f"Error: {provider} HTTP 409 while trying to {action}."
        self.reads.append(url)
        if len(self.reads) == self.fail_on:
            return None, f"Error: {provider} HTTP 500 while trying to {action}."
        if url == _RULES:
            params = kwargs["params"]
            start, size = params.get("$skip", 0), min(params["$top"], self.page_size)
            odata_filter = params.get("$filter", "")
            self.orders.append(params.get("$orderby", ""))
            if (self.refuse_order and "$orderby" in params) or (self.skip == "refused" and start):
                return None, f"Error: {provider} HTTP 400 while trying to {action}."
            if self.skip == "ignored":
                start = 0
        else:
            assert "params" not in kwargs
            start, size, odata_filter = self.links[url]
        self.filters.append(odata_filter)
        body: dict[str, Any] = {"value": self.rules[start : start + size]}
        if self.send_links and start + size < len(self.rules):
            link = self.next_link or f"{_RULES}?$skiptoken=opaque-{start + size}"
            self.links[link] = (start + size, size, odata_filter)
            body["@odata.nextLink"] = link
        return _Response(200, body), None


def _ids(answer: str) -> list[int]:
    """The rules an answer lists, by number, in order."""
    return [int(n) for n in re.findall(r"\bRule (\d+)\b", answer)]


def _page_token(answer: str) -> str:
    found = re.search(r"page_token=(\S+)$", answer)
    assert found, answer[-400:]
    return found.group(1)


@pytest.mark.asyncio
async def test_list_follows_every_page_up_to_count(monkeypatch):
    graph = _PagedGraph(250)
    executor = _executor(monkeypatch, graph)

    answer = await _call(executor, "list_defender_detection_rules", count=500, odata_filter="isEnabled eq true")

    assert answer.startswith("Found 250 custom detection rules")
    assert _ids(answer) == list(range(250))
    assert "remain" not in answer and "artial" not in answer
    assert graph.filters == ["isEnabled eq true"] * 3


@pytest.mark.asyncio
async def test_list_cut_inside_a_page_resumes_without_a_gap_or_a_repeat(monkeypatch):
    graph = _PagedGraph(250)
    executor = _executor(monkeypatch, graph)

    first = await _call(executor, "list_defender_detection_rules", count=120, odata_filter="isEnabled eq true")
    second = await _call(executor, "list_defender_detection_rules", count=30, page_token=_page_token(first))
    third = await _call(executor, "list_defender_detection_rules", count=500, page_token=_page_token(second))

    assert "More custom detection rules remain" in first and "remain" not in third
    assert (len(_ids(first)), len(_ids(second)), len(_ids(third))) == (120, 30, 100)
    assert _ids(first) + _ids(second) + _ids(third) == list(range(250))
    assert set(graph.filters) == {"isEnabled eq true"}
    # The position is the tool's own: Graph never receives it.
    assert not any("#" in url for url in graph.reads)


@pytest.mark.asyncio
async def test_list_cut_at_the_end_of_a_page_resumes_at_the_next_one(monkeypatch):
    executor = _executor(monkeypatch, _PagedGraph(120))

    first = await _call(executor, "list_defender_detection_rules")
    second = await _call(executor, "list_defender_detection_rules", count=1000, page_token=_page_token(first))

    assert _ids(first) == list(range(50)) and _ids(second) == list(range(50, 120))


@pytest.mark.asyncio
async def test_list_returns_the_rules_read_before_a_failed_page(monkeypatch):
    graph = _PagedGraph(250, fail_on=2)
    executor = _executor(monkeypatch, graph)

    answer = await _call(executor, "list_defender_detection_rules", count=500)
    rest = await _call(executor, "list_defender_detection_rules", count=500, page_token=_page_token(answer))

    assert _ids(answer) == list(range(100))
    assert "Partial result" in answer and "HTTP 500" in answer
    assert _ids(rest) == list(range(100, 250))


@pytest.mark.asyncio
async def test_list_answers_a_failed_first_page_with_the_error_alone(monkeypatch):
    executor = _executor(monkeypatch, _PagedGraph(250, fail_on=1))

    answer = await _call(executor, "list_defender_detection_rules", count=500)

    assert answer.startswith("Error:") and "HTTP 500" in answer and "artial" not in answer


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "page_token",
    [
        "https://attacker.example/beta/security/rules/detectionRules?$skiptoken=x",
        "https://graph.microsoft.com.attacker.example/beta/security/rules/detectionRules?$skiptoken=x",
        "https://graph.microsoft.com/beta/users?$top=5",
        f"{_RULES}/72?$top=5",
        _RULES,
        f"{_RULES}?$skiptoken=x#after=-1",
        f"{_RULES}?$skiptoken=x#after=1001",
        f"{_RULES}?$skiptoken=x#after=",
        f"{_RULES}?$skiptoken=x#after=5#after=6",
        f"{_RULES}?$skiptoken=x#other",
    ],
)
async def test_list_refuses_a_foreign_page_token_before_any_request(monkeypatch, page_token):
    graph = _PagedGraph(250)
    executor = _executor(monkeypatch, graph)

    answer = await _call(executor, "list_defender_detection_rules", page_token=page_token)

    assert answer.startswith("Error: page_token must be")
    assert graph.calls == []


@pytest.mark.asyncio
async def test_a_next_link_outside_the_rules_endpoint_is_never_followed(monkeypatch):
    graph = _PagedGraph(250, next_link="https://attacker.example/beta/security/rules/detectionRules?$skiptoken=x")
    executor = _executor(monkeypatch, graph)

    listed = await _call(executor, "list_defender_detection_rules", count=500)
    checked = await _create_new(executor, validate=True)

    assert _ids(listed) == list(range(100))
    assert "not followed" in listed and "attacker.example" not in listed
    assert "not all read (100 read)" in checked
    assert graph.reads == [_RULES, _RULES]


@pytest.mark.asyncio
async def test_a_tenant_without_next_links_is_read_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _PagedGraph(250, links=False)
    executor = _executor(monkeypatch, graph)

    answer = await _call(executor, "list_defender_detection_rules", count=500, odata_filter="isEnabled eq true")

    assert answer.startswith("Found 250 custom detection rules") and _ids(answer) == list(range(250))
    assert "remain" not in answer and "artial" not in answer
    assert graph.filters == ["isEnabled eq true"] * 3
    # One order for every page: $skip counts nothing without it.
    assert graph.orders == ["createdDateTime asc,id asc"] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [5, 50, 100, 120])
async def test_a_cut_list_resumes_on_a_tenant_without_next_links(monkeypatch: pytest.MonkeyPatch, count: int) -> None:
    graph = _PagedGraph(250, links=False)
    executor = _executor(monkeypatch, graph)

    first = await _call(executor, "list_defender_detection_rules", count=count, odata_filter="isEnabled eq true")
    rest = await _call(executor, "list_defender_detection_rules", count=500, page_token=_page_token(first))

    assert "More custom detection rules remain" in first and "artial" not in first
    assert "remain" not in rest and "artial" not in rest
    assert _ids(first) == list(range(count)) and _ids(rest) == list(range(count, 250))
    assert set(graph.filters) == {"isEnabled eq true"} and set(graph.orders) == {"createdDateTime asc,id asc"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("total", "count", "reads"), [(100, 500, 2), (50, 50, 2), (1000, 1000, 11)])
async def test_a_last_page_that_is_full_is_told_from_a_cut_list(
    monkeypatch: pytest.MonkeyPatch, total: int, count: int, reads: int
) -> None:
    graph = _PagedGraph(total, links=False)
    executor = _executor(monkeypatch, graph)

    answer = await _call(executor, "list_defender_detection_rules", count=count)

    assert _ids(answer) == list(range(total)) and len(graph.reads) == reads
    assert "remain" not in answer and "artial" not in answer


@pytest.mark.asyncio
async def test_a_tenant_without_next_links_stops_at_1000_rules_and_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    executor = _executor(monkeypatch, _PagedGraph(1100, links=False))

    answer = await _call(executor, "list_defender_detection_rules", count=5000)
    rest = await _call(executor, "list_defender_detection_rules", count=5000, page_token=_page_token(answer))

    assert _ids(answer) == list(range(1000)) and _ids(rest) == list(range(1000, 1100))


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [50, 500])
async def test_a_tenant_that_ignores_skip_stays_marked_partial(monkeypatch: pytest.MonkeyPatch, count: int) -> None:
    graph = _PagedGraph(250, links=False, skip="ignored")
    executor = _executor(monkeypatch, graph)

    answer = await _call(executor, "list_defender_detection_rules", count=count)
    listing_reads = len(graph.reads)
    checked = await _create_new(executor, validate=True)

    assert _ids(answer) == list(range(min(count, 100))) and listing_reads == 2
    assert "Possibly partial" in answer and "page_token" not in answer
    assert "may not all have been read (100 read)" in checked


@pytest.mark.asyncio
async def test_a_tenant_that_refuses_skip_answers_the_rules_read_as_partial(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _PagedGraph(250, links=False, skip="refused")
    executor = _executor(monkeypatch, graph)

    answer = await _call(executor, "list_defender_detection_rules", count=500)

    assert _ids(answer) == list(range(100)) and len(graph.reads) == 2
    assert "Partial result" in answer and "HTTP 400" in answer and "createdDateTime" in answer
    # The same page would be refused again.
    assert "page_token" not in answer


@pytest.mark.asyncio
async def test_a_refused_order_is_read_in_the_order_of_graph(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _PagedGraph(250, links=False, refuse_order=True)
    executor = _executor(monkeypatch, graph)

    answer = await _call(executor, "list_defender_detection_rules", count=500)

    assert _ids(answer) == list(range(250)) and "artial" not in answer
    assert graph.orders == ["createdDateTime asc,id asc", "", "", ""]


@pytest.mark.asyncio
async def test_a_failed_page_without_next_links_is_resumed(monkeypatch: pytest.MonkeyPatch) -> None:
    executor = _executor(monkeypatch, _PagedGraph(250, links=False, fail_on=2))

    answer = await _call(executor, "list_defender_detection_rules", count=500)
    rest = await _call(executor, "list_defender_detection_rules", count=500, page_token=_page_token(answer))

    assert "Partial result" in answer and "HTTP 500" in answer
    assert _ids(answer) == list(range(100)) and _ids(rest) == list(range(100, 250))


@pytest.mark.asyncio
async def test_a_rule_met_twice_is_listed_once(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _PagedGraph(150, links=False)
    # What a rule created between two pages does to a tenant that sorts it first.
    graph.rules.insert(100, graph.rules[99])
    executor = _executor(monkeypatch, graph)

    answer = await _call(executor, "list_defender_detection_rules", count=500)

    assert _ids(answer) == list(range(150)) and "artial" not in answer


@pytest.mark.asyncio
async def test_the_create_check_sees_a_duplicate_past_the_first_page(monkeypatch: pytest.MonkeyPatch) -> None:
    executor = _executor(monkeypatch, _PagedGraph(250, links=False))

    answer = await _call(
        executor,
        "create_defender_detection_rule",
        display_name="Rule 200",
        query="DeviceNetworkEvents | project Timestamp, DeviceId, ReportId",
        alert_title="Brand new title",
        validate=True,
    )
    new = await _create_new(executor, validate=True)

    assert not answer.startswith("Applicable") and "Rule 200" in answer and "r200" in answer
    assert new.startswith("Applicable") and new.endswith("(nothing written)."), new


@pytest.mark.asyncio
async def test_list_without_arguments_on_a_small_tenant_answers_as_before(monkeypatch):
    graph = _PagedGraph(3)
    executor = _executor(monkeypatch, graph)

    answer = await _call(executor, "list_defender_detection_rules")

    rules = df.format_entity_list(graph.rules, df._fmt_detection_rule, noun="custom detection rule")
    assert answer == f"{rules}\n\n{df._NO_RUN_HISTORY}"
    assert [(c["url"], c["params"]) for c in graph.calls] == [
        (_RULES, {"$orderby": "createdDateTime asc,id asc", "$top": 50})
    ]


@pytest.mark.asyncio
async def test_list_stops_at_1000_rules_and_says_so(monkeypatch):
    graph = _PagedGraph(1100)
    executor = _executor(monkeypatch, graph)

    answer = await _call(executor, "list_defender_detection_rules", count=5000)
    rest = await _call(executor, "list_defender_detection_rules", count=5000, page_token=_page_token(answer))

    assert _ids(answer) == list(range(1000)) and _ids(rest) == list(range(1000, 1100))


async def _create_new(executor: CallableToolExecutor, **arguments: Any) -> str:
    """A rule that clashes with none of the stored ones."""
    return await _call(
        executor,
        "create_defender_detection_rule",
        display_name="Brand new",
        query="DeviceNetworkEvents | project Timestamp, DeviceId, ReportId",
        alert_title="Brand new title",
        **arguments,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("total", "fail_on", "read"), [(1100, 0, 1000), (250, 2, 100)])
async def test_the_create_check_says_when_the_rules_were_not_all_read(monkeypatch, total, fail_on, read):
    executor = _executor(monkeypatch, _PagedGraph(total, fail_on=fail_on))

    answer = await _create_new(executor, validate=True)

    assert answer.startswith("Applicable"), answer
    assert f"The existing rules were not all read ({read} read)" in answer


@pytest.mark.asyncio
async def test_the_create_check_adds_nothing_when_every_rule_was_read(monkeypatch):
    executor = _executor(monkeypatch, _PagedGraph(250))

    answer = await _create_new(executor, validate=True)

    assert answer.startswith("Applicable") and answer.endswith("(nothing written)."), answer


@pytest.mark.asyncio
@pytest.mark.parametrize(("total", "fail_on", "read"), [(1100, 0, 1000), (250, 2, 100), (250, 1, 0)])
async def test_a_409_says_when_the_rules_were_not_all_read(monkeypatch, total, fail_on, read):
    executor = _executor(monkeypatch, _PagedGraph(total, fail_on=fail_on))

    answer = await _create_new(executor)

    assert "HTTP 409" in answer and f"not all read ({read} read)" in answer
    assert "no existing rule" not in answer


@pytest.mark.asyncio
async def test_a_409_with_every_rule_read_says_that_none_matches(monkeypatch):
    executor = _executor(monkeypatch, _PagedGraph(250))

    answer = await _create_new(executor)

    assert "no existing rule reads as the display name" in answer and "not all read" not in answer


@pytest.mark.asyncio
async def test_create_sends_the_rule_and_returns_its_id(monkeypatch):
    graph = _Graph((201, {"id": "72"}))
    executor = _executor(monkeypatch, graph)

    answer = await _call(
        executor,
        "create_defender_detection_rule",
        display_name="Node spawns a shell",
        query=_QUERY,
        alert_title="Test rule",
        period="24H",
        severity="Low",
        category="Execution",
        mitre_techniques=["T1059"],
        impacted_assets=[{"type": "device", "identifier": "DeviceId"}],
    )

    assert "id: 72" in answer
    call = graph.calls[0]
    assert call["method"] == "post" and call["url"] == _RULES
    body = call["json"]
    assert body["displayName"] == "Node spawns a shell"
    assert body["isEnabled"] is True
    assert body["queryCondition"] == {"queryText": _QUERY}
    assert body["schedule"] == {"period": "24H"}
    template = body["detectionAction"]["alertTemplate"]
    assert template["title"] == "Test rule" and template["severity"] == "low"
    assert template["mitreTechniques"] == ["T1059"]
    # Graph removed alertTemplate.impactedAssets on 2026-10-01: the mapping
    # travels as entityMappings, else the service drops it silently.
    assert "impactedAssets" not in template
    assert template["entityMappings"] == {"hosts": [{"deviceIdColumn": "DeviceId"}]}
    # responseActions was removed from the Graph resource on 2026-10-01 (#6378); no action, no set sent.
    assert "responseActions" not in body["detectionAction"]
    assert "automatedActions" not in body["detectionAction"]


@pytest.mark.asyncio
async def test_create_maps_each_asset_kind_and_field(monkeypatch):
    graph = _Graph((201, {"id": "73"}))
    executor = _executor(monkeypatch, graph)

    await _call(
        executor,
        "create_defender_detection_rule",
        display_name="x",
        query=_WIDE_QUERY,
        alert_title="x",
        impacted_assets=[
            {"type": "device", "identifier": "DeviceName", "field": "nameColumn"},
            {"type": "user", "identifier": "AccountObjectId"},
            {"type": "mailbox", "identifier": "RecipientEmailAddress"},
        ],
    )

    template = graph.calls[0]["json"]["detectionAction"]["alertTemplate"]
    assert template["entityMappings"] == {
        "hosts": [{"nameColumn": "DeviceName"}],
        "accounts": [{"aadUserIdColumn": "AccountObjectId"}],
        "mailboxes": [{"primaryAddressColumn": "RecipientEmailAddress"}],
    }


@pytest.mark.asyncio
async def test_create_without_assets_sends_no_mapping_and_refuses_a_wrong_field(monkeypatch):
    graph = _Graph((201, {"id": "74"}))
    executor = _executor(monkeypatch, graph)

    await _call(executor, "create_defender_detection_rule", display_name="x", query=_QUERY, alert_title="x")
    refused = await _call(
        executor,
        "create_defender_detection_rule",
        display_name="x",
        query=_QUERY,
        alert_title="x",
        impacted_assets=[{"type": "mailbox", "identifier": "X", "field": "deviceIdColumn"}],
    )

    assert "entityMappings" not in graph.calls[0]["json"]["detectionAction"]["alertTemplate"]
    assert "primaryAddressColumn" in refused and len(graph.calls) == 1


@pytest.mark.asyncio
async def test_get_shows_the_entity_mappings_and_legacy_assets(monkeypatch):
    legacy = {
        **_STORED_RULE,
        "detectionAction": {
            "alertTemplate": {
                "title": "Old",
                "impactedAssets": [
                    {"@odata.type": "#microsoft.graph.security.impactedDeviceAsset", "identifier": "deviceId"}
                ],
            }
        },
    }
    graph = _Graph((200, _STORED_RULE), (200, legacy))
    executor = _executor(monkeypatch, graph)

    got = await _call(executor, "get_defender_detection_rule", rule_id="72")
    old = await _call(executor, "get_defender_detection_rule", rule_id="71")

    assert "Impacted assets: hosts(deviceIdColumn=DeviceId)" in got
    assert "Impacted assets: impactedDeviceAsset=deviceId" in old


@pytest.mark.asyncio
async def test_update_sends_entity_mappings_and_drops_the_removed_property(monkeypatch):
    legacy_template = {
        **_STORED_RULE["detectionAction"]["alertTemplate"],
        "impactedAssets": [{"@odata.type": "#microsoft.graph.security.impactedDeviceAsset", "identifier": "x"}],
    }
    stored = {
        **_STORED_RULE,
        "queryCondition": {"queryText": _WIDE_QUERY},
        "detectionAction": {"alertTemplate": legacy_template, "responseActions": []},
    }
    graph = _Graph((200, stored), (200, {}))
    executor = _executor(monkeypatch, graph)

    await _call(
        executor,
        "update_defender_detection_rule",
        rule_id="72",
        impacted_assets=[{"type": "user", "identifier": "AccountUpn", "field": "upnColumn"}],
    )

    template = graph.calls[1]["json"]["detectionAction"]["alertTemplate"]
    assert template["entityMappings"] == {"accounts": [{"upnColumn": "AccountUpn"}]}
    assert "impactedAssets" not in template


@pytest.mark.asyncio
async def test_create_refuses_an_unknown_period_before_any_call(monkeypatch):
    graph = _Graph()
    executor = _executor(monkeypatch, graph)
    answer = await _call(
        executor, "create_defender_detection_rule", display_name="x", query=_QUERY, alert_title="x", period="6H"
    )
    assert "period must be one of" in answer
    assert graph.calls == []


@pytest.mark.asyncio
async def test_get_and_list_show_the_stored_fields(monkeypatch):
    graph = _Graph((200, _STORED_RULE), (200, {"value": [_STORED_RULE]}))
    executor = _executor(monkeypatch, graph)

    got = await _call(executor, "get_defender_detection_rule", rule_id="72")
    listed = await _call(executor, "list_defender_detection_rules", odata_filter="isEnabled eq true")

    assert graph.calls[0]["url"] == f"{_RULES}/72"
    for text in ("Node spawns a shell", "id: 72", "Period: 24H", "Severity: low", "T1059", "DeviceId", _QUERY):
        assert text in got
    assert graph.calls[1]["params"] == {
        "$top": 50,
        "$filter": "isEnabled eq true",
        "$orderby": "createdDateTime asc,id asc",
    }
    assert "Node spawns a shell (id: 72)" in listed
    # isEnabled and period, which Graph still returns, are shown when their replacements are absent.
    for answer in (got, listed):
        assert "Enabled: True | Period: 24H | Severity: low" in answer


_NO_HISTORY = "Last run: not available (Microsoft Graph no longer returns run history"


@pytest.mark.asyncio
async def test_a_rule_without_run_details_says_run_history_is_not_available(monkeypatch: pytest.MonkeyPatch) -> None:
    """Graph retired lastRunDetails (#6510): said once, never as a blank last run."""
    rules = [{**_STORED_RULE, "id": rule_id} for rule_id in ("72", "73", "74")]
    graph = _Graph((200, _STORED_RULE), (200, {"value": rules}), (200, {"value": []}))
    executor = _executor(monkeypatch, graph)

    got = await _call(executor, "get_defender_detection_rule", rule_id="72")
    listed = await _call(executor, "list_defender_detection_rules")
    empty = await _call(executor, "list_defender_detection_rules")

    for answer in (got, listed):
        assert answer.count(_NO_HISTORY) == 1
        assert answer.count("Last run:") == 1
        assert "Defender portal" in answer
    assert all(f"(id: {rule_id})" in listed for rule_id in ("72", "73", "74"))
    assert "Last run" not in empty


@pytest.mark.asyncio
async def test_run_details_are_shown_when_graph_returns_them(monkeypatch: pytest.MonkeyPatch) -> None:
    rule = {**_STORED_RULE, "lastRunDetails": {"lastRunDateTime": "2026-11-10T09:00:00Z", "status": "completed"}}
    graph = _Graph((200, rule), (200, {"value": [rule]}))
    executor = _executor(monkeypatch, graph)

    got = await _call(executor, "get_defender_detection_rule", rule_id="72")
    listed = await _call(executor, "list_defender_detection_rules")

    for answer in (got, listed):
        assert "Last run: 2026-11-10T09:00:00 completed" in answer
        assert _NO_HISTORY not in answer


@pytest.mark.asyncio
async def test_the_status_and_the_new_schedule_fields_are_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    """``status`` tells a rule Defender turned off from one a person did; frequency and lookback replace period."""
    rule = {
        **_STORED_RULE,
        "isEnabled": False,
        "status": "autoDisabled",
        "schedule": {"frequency": "PT1H", "lookback": "PT4H"},
    }
    graph = _Graph((200, rule), (200, {"value": [rule]}))
    executor = _executor(monkeypatch, graph)

    got = await _call(executor, "get_defender_detection_rule", rule_id="72")
    listed = await _call(executor, "list_defender_detection_rules")

    for answer in (got, listed):
        assert "Status: autoDisabled | Frequency: PT1H | Lookback: PT4H | Severity: low" in answer
        assert "?" not in answer


def test_the_descriptions_do_not_promise_a_last_run() -> None:
    executor = CallableToolExecutor()
    tools = {t.name: t for t in df.build_tools(token="tenant||client||secret", executor=executor)}
    for name in ("list_defender_detection_rules", "get_defender_detection_rule"):
        assert "last run" not in tools[name].description.lower()
        assert "Defender portal" in tools[name].description


@pytest.mark.asyncio
async def test_update_patches_only_the_given_alert_fields(monkeypatch):
    graph = _Graph((200, _STORED_RULE), (200, {}))
    executor = _executor(monkeypatch, graph)

    answer = await _call(
        executor, "update_defender_detection_rule", rule_id="72", alert_title="Renamed", severity="medium"
    )

    assert "updated" in answer and "severity" in answer and "title" in answer
    read, patch = graph.calls
    assert read["method"] == "get" and patch["method"] == "patch"
    assert patch["url"] == f"{_RULES}/72"
    assert set(patch["json"]) == {"detectionAction"}
    template = patch["json"]["detectionAction"]["alertTemplate"]
    assert template["title"] == "Renamed" and template["severity"] == "medium"
    # The fields not given are sent back as stored.
    assert template["category"] == "Execution" and template["mitreTechniques"] == ["T1059"]


@pytest.mark.asyncio
async def test_update_of_a_top_level_field_reads_nothing(monkeypatch):
    graph = _Graph((200, {}))
    executor = _executor(monkeypatch, graph)
    await _call(executor, "update_defender_detection_rule", rule_id="72", enabled=False)
    assert len(graph.calls) == 1
    assert graph.calls[0]["json"] == {"isEnabled": False}


@pytest.mark.asyncio
async def test_delete_then_get_says_not_found(monkeypatch):
    graph = _Graph((204, {}), (404, {}))
    executor = _executor(monkeypatch, graph)

    deleted = await _call(executor, "delete_defender_detection_rule", rule_id="72")
    got = await _call(executor, "get_defender_detection_rule", rule_id="72")

    assert deleted == "Custom detection rule 72 deleted."
    assert graph.calls[0]["method"] == "delete"
    assert "404" in got


@pytest.mark.asyncio
async def test_a_403_names_the_permission_to_grant(monkeypatch):
    # Each tool retries once after a 403 with a fresh token (#2386): two calls each.
    graph = _Graph((403, {}), (403, {}), (403, {}), (403, {}))
    executor = _executor(monkeypatch, graph)

    write = await _call(executor, "create_defender_detection_rule", display_name="x", query=_QUERY, alert_title="x")
    read = await _call(executor, "list_defender_detection_rules")

    assert "CustomDetection.ReadWrite.All" in write
    assert "CustomDetection.Read.All" in read
    assert "admin consent" in write
    assert len(graph.calls) == 4


def _jwt(claims: dict[str, Any]) -> str:
    import base64
    import json

    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"e30.{body}.sig"


@pytest.mark.asyncio
async def test_a_403_carries_the_graph_error_and_the_token_verdict(monkeypatch):
    """#2386: status, Graph code and message, request id, and whether the token
    carried the permission (it did: the app permission is not the cause)."""
    error = {
        "error": {"code": "Forbidden", "message": "Insufficient privileges", "innerError": {"request-id": "rq-42"}}
    }
    graph = _Graph((403, error), (403, error))
    monkeypatch.setattr(df, "safe_request", graph)

    async def _scoped_token(*_a, **_k) -> str:
        return _jwt({"roles": ["CustomDetection.ReadWrite.All"]})

    monkeypatch.setattr(df, "_get_token", _scoped_token)
    executor = CallableToolExecutor()
    df.build_tools(token="tenant||client||secret", executor=executor)

    answer = await _call(executor, "list_defender_detection_rules")

    assert "HTTP 403" in answer and "Forbidden" in answer and "Insufficient privileges" in answer
    assert "request-id rq-42" in answer
    assert "not the cause" in answer


@pytest.mark.asyncio
async def test_a_403_then_a_fresh_token_succeeds(monkeypatch):
    """#2386: a token minted before the admin consent is dropped and the call retried."""
    graph = _Graph((403, {}), (200, {"value": []}))
    executor = _executor(monkeypatch, graph)
    dropped: list[str] = []
    monkeypatch.setattr(df, "drop_cached_app_token", lambda key: dropped.append(key))

    answer = await _call(executor, "list_defender_detection_rules")

    assert not answer.startswith("Error")
    assert len(graph.calls) == 2
    assert len(dropped) == 1


@pytest.mark.asyncio
async def test_update_replaces_the_mitre_techniques_whole(monkeypatch):
    graph = _Graph((200, _STORED_RULE), (200, {}), (200, _STORED_RULE), (200, {}))
    executor = _executor(monkeypatch, graph)

    await _call(executor, "update_defender_detection_rule", rule_id="72", mitre_techniques=["T1059", "T1059.001"])
    await _call(executor, "update_defender_detection_rule", rule_id="72", mitre_techniques=[])

    first = graph.calls[1]["json"]["detectionAction"]["alertTemplate"]
    assert first["mitreTechniques"] == ["T1059", "T1059.001"]
    assert first["tactics"] == [
        {"tactic": "Execution", "techniques": [{"technique": "T1059", "subTechniques": ["T1059.001"]}]}
    ]
    cleared = graph.calls[3]["json"]["detectionAction"]["alertTemplate"]
    assert cleared["mitreTechniques"] == [] and cleared["tactics"] == [{"tactic": "Execution", "techniques": []}]


class _TimedOutGraph(_Graph):
    """The write answers a timeout; the reads answer from the queue."""

    async def __call__(self, _client, method, url, provider, action, **kwargs):
        if method in ("post", "patch"):
            self.calls.append({"method": method, "url": url, "action": action, **kwargs})
            return (
                None,
                f"Error: {provider} request timed out while trying to {action}. The service may be slow or overloaded.",
            )
        return await super().__call__(_client, method, url, provider, action, **kwargs)


@pytest.mark.asyncio
async def test_a_create_that_times_out_finds_the_rule_instead_of_a_duplicate(monkeypatch):
    graph = _TimedOutGraph((200, {"value": [_STORED_RULE]}))
    executor = _executor(monkeypatch, graph)

    answer = await _call(
        executor, "create_defender_detection_rule", display_name="Node spawns a shell", query=_QUERY, alert_title="x"
    )

    assert "id: 72" in answer and "do not create it again" in answer
    assert graph.calls[1]["params"] == {"$filter": "displayName eq 'Node spawns a shell'"}


@pytest.mark.asyncio
async def test_a_create_that_times_out_and_left_nothing_says_a_retry_is_safe(monkeypatch):
    graph = _TimedOutGraph((200, {"value": []}))
    executor = _executor(monkeypatch, graph)
    answer = await _call(executor, "create_defender_detection_rule", display_name="x", query=_QUERY, alert_title="x")
    assert "timed out" in answer and "safe to create it again" in answer


@pytest.mark.asyncio
async def test_an_incident_update_that_times_out_is_read_back(monkeypatch):
    graph = _TimedOutGraph((200, {"id": "9", "status": "resolved"}), (200, {"id": "9", "status": "active"}))
    executor = _executor(monkeypatch, graph)

    applied = await _call(executor, "update_defender_incident", incident_id="9", status="resolved")
    not_applied = await _call(executor, "update_defender_incident", incident_id="9", status="resolved")

    assert "updated" in applied and "do not retry" in applied
    assert "does not show status" in not_applied and "safe to retry" in not_applied


@pytest.mark.asyncio
async def test_a_comment_that_times_out_is_not_posted_twice(monkeypatch):
    stored = {"id": "9", "comments": [{"comment": "Closed as benign"}]}
    graph = _TimedOutGraph((200, stored), (200, {"id": "9", "comments": []}), (500, {}))
    executor = _executor(monkeypatch, graph)

    there = await _call(executor, "add_defender_incident_comment", incident_id="9", comment="Closed as benign")
    absent = await _call(executor, "add_defender_alert_comment", alert_id="a1", comment="Closed as benign")
    unknown = await _call(executor, "add_defender_incident_comment", incident_id="9", comment="Closed as benign")

    assert "do not post it again" in there
    assert "safe to post it again" in absent
    assert "Outcome unknown" in unknown


def test_the_catalog_lists_the_permission():
    from app.api.v1.integration_catalog import PROVIDER_CATALOG

    scopes = [p["scope"] for p in PROVIDER_CATALOG["defender"]["setup_guide"]["permissions"]]
    assert "CustomDetection.ReadWrite.All (Graph)" in scopes
