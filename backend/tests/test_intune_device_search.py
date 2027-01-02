"""Intune device search goes through ``$filter``, never ``$search``.

Graph answers ``$search`` on ``/deviceManagement/managedDevices`` with HTTP 400
("The query parameter '$search' is not supported"), so ``intune_list_devices``
turns ``search`` into ``startswith(deviceName,'...')``, or
``userPrincipalName eq '...'`` when the value is an email, and joins it with
the other criteria using ``and``, the caller's own ``filter`` in parentheses.

The tool runs for real against a fake Graph served through
``httpx.MockTransport``: ``safe_request`` and ``AutoRefreshClient`` are the
production code paths. The fake refuses ``$search`` and any clause it does not
know the way Graph does, evaluates ``startswith`` and ``eq``
case-insensitively, as Graph does, and applies OData precedence: ``and``
binds tighter than ``or``, parentheses group.

It also drops matches the way a live tenant did on 2026-12-28 (#7061): an ``or`` of
``azureADDeviceId`` clauses answers the first one only, any other ``or`` naming
``azureADDeviceId`` or ``userPrincipalName`` answers nothing, and ``in`` is an HTTP 500.
A ``ne`` condition is ignored, which gives the answers a live tenant gave (#7585).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from app.integrations.providers import intune
from app.tools.base import CallableToolExecutor, ToolCall, ToolResult

DEVICES_PATH = "/v1.0/deviceManagement/managedDevices"

DEVICES: list[dict[str, Any]] = [
    {
        "id": "d-0065",
        "azureADDeviceId": "entra-0065",
        "deviceName": "LAPT-FILI-0065",
        "userPrincipalName": "jane.smith@example.com",
        "operatingSystem": "Windows",
        "complianceState": "compliant",
        "managementAgent": "mdm",
    },
    {
        "id": "d-0071",
        "azureADDeviceId": "entra-0071",
        "deviceName": "LAPT-FILI-0071",
        "userPrincipalName": "jane.smith@example.com",
        "operatingSystem": "macOS",
        "complianceState": "noncompliant",
        "managementAgent": "mdm",
        "lastSyncDateTime": "2026-03-01T00:00:00Z",
    },
    {
        "id": "d-0003",
        "azureADDeviceId": "entra-0003",
        "deviceName": "DESK-FILI-0003",
        "userPrincipalName": "jane.doe@filigran.io",
        "operatingSystem": "Windows",
        "complianceState": "noncompliant",
        "managementAgent": "mdm",
    },
    {
        "id": "d-0004",
        "azureADDeviceId": "entra-0004",
        "deviceName": "DESK-FILI-0004",
        "userPrincipalName": "jane.doe@filigran.io",
        "operatingSystem": "Windows",
        "complianceState": "noncompliant",
        "managementAgent": "eas",
        "lastSyncDateTime": "2026-01-01T00:00:00Z",
    },
    {
        "id": "d-0009",
        "azureADDeviceId": "entra-0009",
        "deviceName": "O'BRIEN-PC",
        "userPrincipalName": "sean.o'brien@filigran.io",
        "operatingSystem": "Windows",
        "complianceState": "compliant",
        "managementAgent": "mdm",
    },
]

Predicate = Callable[[dict[str, Any]], bool]

_TOKEN = re.compile(
    r"\s*(?:"
    r"startswith\((?P<prefix_of>\w+),'(?P<prefix>(?:[^']|'')*)'\)"
    r"|(?P<equal_to>\w+) eq '(?P<value>(?:[^']|'')*)'"
    r"|(?P<ignored>\w+) ne '(?:[^']|'')*'"
    r"|(?P<before>\w+) lt (?P<instant>[^\s()]+)"
    r"|(?P<keyword>(?:and|or)\b|\(|\))"
    r")"
)


def _literal(raw: str) -> str:
    return raw.replace("''", "'").lower()


def _startswith(prop: str, prefix: str) -> Predicate:
    return lambda device: str(device.get(prop, "")).lower().startswith(prefix)


def _equals(prop: str, value: str) -> Predicate:
    return lambda device: str(device.get(prop, "")).lower() == value


def _before(prop: str, instant: str) -> Predicate:
    return lambda device: prop in device and device[prop] < instant


def _tokens(expression: str) -> tuple[list[str | Predicate], list[str]]:
    """The tokens, and the property each one names (empty for a keyword)."""
    tokens: list[str | Predicate] = []
    properties: list[str] = []
    position, end = 0, len(expression.rstrip())
    while position < end:
        match = _TOKEN.match(expression, position)
        if match is None:
            raise ValueError(f"unknown clause at {expression[position:]!r}")
        position = match.end()
        properties.append(match["prefix_of"] or match["equal_to"] or match["ignored"] or match["before"] or "")
        if match["keyword"]:
            tokens.append(match["keyword"])
        elif match["prefix_of"]:
            tokens.append(_startswith(match["prefix_of"], _literal(match["prefix"])))
        elif match["ignored"]:
            tokens.append(lambda _device: True)
        elif match["before"]:
            tokens.append(_before(match["before"], match["instant"]))
        else:
            tokens.append(_equals(match["equal_to"], _literal(match["value"])))
    return tokens, properties


class _FilterParser:
    """``or`` of ``and`` groups of comparisons or parenthesised expressions."""

    def __init__(self, expression: str) -> None:
        self.tokens, self.properties = _tokens(expression)
        self.position = 0

    def parse(self) -> Predicate:
        predicate = self._disjunction()
        if self.position != len(self.tokens):
            raise ValueError("trailing tokens")
        return predicate

    def _take(self, keyword: str) -> bool:
        if self.position < len(self.tokens) and self.tokens[self.position] == keyword:
            self.position += 1
            return True
        return False

    def _disjunction(self) -> Predicate:
        start = self.position
        terms = [self._conjunction()]
        while self._take("or"):
            terms.append(self._conjunction())
        named = {name for name in self.properties[start : self.position] if name}
        if len(terms) > 1 and named == {"azureADDeviceId"}:
            return terms[0]
        if len(terms) > 1 and named & {"azureADDeviceId", "userPrincipalName"}:
            return lambda _device: False
        return lambda device: any(term(device) for term in terms)

    def _conjunction(self) -> Predicate:
        factors = [self._factor()]
        while self._take("and"):
            factors.append(self._factor())
        return lambda device: all(factor(device) for factor in factors)

    def _factor(self) -> Predicate:
        if self._take("("):
            inner = self._disjunction()
            if not self._take(")"):
                raise ValueError("unbalanced parenthesis")
            return inner
        token = self.tokens[self.position] if self.position < len(self.tokens) else None
        if not callable(token):
            raise ValueError("expected a comparison")
        self.position += 1
        return token


def _graph_error(message: str) -> httpx.Response:
    return httpx.Response(
        400,
        json={
            "error": {
                "code": "BadRequest",
                "message": message,
                "innerError": {"request-id": "5bacff79-0000-0000-0000-000000000000"},
            }
        },
    )


class FakeGraph:
    """``GET managedDevices`` with Graph's ``$search`` refusal and a small ``$filter`` evaluator.

    *page_size* caps a page under ``$top``; *send_links* False leaves the next link out, as in #7024.
    """

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.failure: httpx.Response | None = None
        self.fail_on = 0
        self.devices = DEVICES
        self.page_size = 1000
        self.send_links = True
        self.next_link = "https://graph.microsoft.com" + DEVICES_PATH
        self.pages: dict[str, list[dict[str, Any]]] = {}

    def _page(self, devices: list[dict[str, Any]], size: int) -> httpx.Response:
        body: dict[str, Any] = {"value": devices[:size]}
        if self.send_links and len(devices) > size:
            token = f"opaque-{len(self.pages)}"
            self.pages[token] = devices[size:]
            body["@odata.nextLink"] = f"{self.next_link}?$skiptoken={token}"
        return httpx.Response(200, json=body)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.url.path == DEVICES_PATH, request.url
        if self.failure is not None:
            return self.failure
        if len(self.requests) == self.fail_on:
            return httpx.Response(500, json={"error": {"message": "boom"}})
        params = request.url.params
        if "$skiptoken" in params:
            return self._page(self.pages[params["$skiptoken"]], self.page_size)
        if "$search" in params:
            return _graph_error("The query parameter '$search' is not supported.")
        devices = self.devices
        if " in (" in params.get("$filter", ""):
            return httpx.Response(500, json={"error": {"message": "Internal error"}})
        if "$filter" in params:
            try:
                predicate = _FilterParser(params["$filter"]).parse()
            except ValueError:
                return _graph_error("Invalid filter clause")
            devices = [d for d in devices if predicate(d)]
        return self._page(devices, min(int(params.get("$top", "1000")), self.page_size))

    @property
    def last_filter(self) -> str | None:
        return self.requests[-1].url.params.get("$filter")

    @property
    def filters(self) -> list[str | None]:
        return [request.url.params.get("$filter") for request in self.requests]


@pytest.fixture
def graph(monkeypatch: pytest.MonkeyPatch) -> FakeGraph:
    fake = FakeGraph()
    real_client = httpx.AsyncClient

    class _Client(real_client):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(fake)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    return fake


async def _list_devices(**arguments: Any) -> ToolResult:
    executor = CallableToolExecutor()
    intune.build_tools("tok", executor)
    return await executor.execute_tool(ToolCall(id="c1", name="intune_list_devices", arguments=arguments))


def _device_names(result: ToolResult) -> set[str]:
    return {d["deviceName"] for d in DEVICES if f"• {d['deviceName']} (ID:" in result.content}


@pytest.mark.asyncio
async def test_search_by_device_name_returns_the_device(graph: FakeGraph) -> None:
    result = await _list_devices(search="LAPT-FILI-0065")

    assert not result.is_error
    assert _device_names(result) == {"LAPT-FILI-0065"}
    request = graph.requests[-1]
    assert request.url.params["$filter"] == "startswith(deviceName,'LAPT-FILI-0065')"
    assert "$search" not in request.url.params
    assert "$orderby" not in request.url.params
    assert "ConsistencyLevel" not in request.headers


@pytest.mark.asyncio
async def test_search_without_a_match_is_an_empty_list_not_an_error(graph: FakeGraph) -> None:
    result = await _list_devices(search="dexpc")

    assert not result.is_error
    assert result.content == "No devices found."
    assert graph.last_filter == "startswith(deviceName,'dexpc')"


@pytest.mark.asyncio
async def test_search_by_email_matches_the_owner(graph: FakeGraph) -> None:
    result = await _list_devices(search="jane.smith@example.com")

    assert not result.is_error
    assert _device_names(result) == {"LAPT-FILI-0065", "LAPT-FILI-0071"}
    assert graph.last_filter == "userPrincipalName eq 'jane.smith@example.com'"


@pytest.mark.asyncio
async def test_search_keeps_the_value_as_given(graph: FakeGraph) -> None:
    result = await _list_devices(search="  lapt-fili ")

    assert graph.last_filter == "startswith(deviceName,'lapt-fili')"
    assert _device_names(result) == {"LAPT-FILI-0065", "LAPT-FILI-0071"}


@pytest.mark.asyncio
async def test_filter_and_compliance_state_combine(graph: FakeGraph) -> None:
    result = await _list_devices(filter="managementAgent eq 'mdm'", compliance_state="noncompliant")

    assert not result.is_error
    assert graph.last_filter == "(managementAgent eq 'mdm') and complianceState eq 'noncompliant'"
    assert _device_names(result) == {"LAPT-FILI-0071", "DESK-FILI-0003"}


@pytest.mark.asyncio
async def test_a_filter_alone_is_sent_as_given(graph: FakeGraph) -> None:
    result = await _list_devices(filter="  managementAgent eq 'eas' ")

    assert graph.last_filter == "managementAgent eq 'eas'"
    assert _device_names(result) == {"DESK-FILI-0004"}


@pytest.mark.asyncio
async def test_an_or_filter_cannot_escape_the_other_criteria(graph: FakeGraph) -> None:
    by_search = await _list_devices(
        filter="operatingSystem eq 'Windows' or operatingSystem eq 'macOS'",
        search="LAPT",
    )
    assert graph.filters == [
        "(operatingSystem eq 'Windows') and startswith(deviceName,'LAPT')",
        "(operatingSystem eq 'macOS') and startswith(deviceName,'LAPT')",
    ]
    assert _device_names(by_search) == {"LAPT-FILI-0065", "LAPT-FILI-0071"}

    by_owner = await _list_devices(
        filter="complianceState eq 'compliant' or complianceState eq 'noncompliant'",
        user_principal_name="jane.doe@filigran.io",
    )
    assert graph.filters[2:] == [
        "(complianceState eq 'compliant') and userPrincipalName eq 'jane.doe@filigran.io'",
        "(complianceState eq 'noncompliant') and userPrincipalName eq 'jane.doe@filigran.io'",
    ]
    assert _device_names(by_owner) == {"DESK-FILI-0003", "DESK-FILI-0004"}


@pytest.mark.asyncio
async def test_every_criterion_joins_with_and(graph: FakeGraph) -> None:
    result = await _list_devices(
        filter="managementAgent eq 'mdm'",
        compliance_state="noncompliant",
        operating_system=" Windows ",
        search="DESK",
    )

    assert graph.last_filter == (
        "(managementAgent eq 'mdm') and complianceState eq 'noncompliant' "
        "and operatingSystem eq 'Windows' and startswith(deviceName,'DESK')"
    )
    assert _device_names(result) == {"DESK-FILI-0003"}


@pytest.mark.asyncio
async def test_top_stays_within_graph_page_bounds(graph: FakeGraph) -> None:
    await _list_devices(top=0)
    assert graph.requests[-1].url.params["$top"] == "1"

    await _list_devices(top=500)
    assert graph.requests[-1].url.params["$top"] == "100"


@pytest.mark.asyncio
async def test_device_name_is_an_exact_match(graph: FakeGraph) -> None:
    result = await _list_devices(device_name="DESK-FILI-0003")

    assert graph.last_filter == "deviceName eq 'DESK-FILI-0003'"
    assert _device_names(result) == {"DESK-FILI-0003"}


@pytest.mark.asyncio
async def test_user_principal_name_is_an_exact_match(graph: FakeGraph) -> None:
    result = await _list_devices(user_principal_name="jane.doe@filigran.io", compliance_state="noncompliant")

    assert graph.last_filter == ("complianceState eq 'noncompliant' and userPrincipalName eq 'jane.doe@filigran.io'")
    assert _device_names(result) == {"DESK-FILI-0003", "DESK-FILI-0004"}


@pytest.mark.asyncio
async def test_single_quotes_are_escaped(graph: FakeGraph) -> None:
    by_name = await _list_devices(search="O'Brien")
    assert graph.last_filter == "startswith(deviceName,'O''Brien')"
    assert _device_names(by_name) == {"O'BRIEN-PC"}

    by_owner = await _list_devices(search="sean.o'brien@filigran.io")
    assert graph.last_filter == "userPrincipalName eq 'sean.o''brien@filigran.io'"
    assert _device_names(by_owner) == {"O'BRIEN-PC"}

    exact = await _list_devices(device_name="O'BRIEN-PC", user_principal_name="sean.o'brien@filigran.io")
    assert graph.last_filter == ("deviceName eq 'O''BRIEN-PC' and userPrincipalName eq 'sean.o''brien@filigran.io'")
    assert _device_names(exact) == {"O'BRIEN-PC"}


@pytest.mark.asyncio
async def test_a_refused_filter_returns_graph_message_and_the_filterable_properties(
    graph: FakeGraph,
) -> None:
    result = await _list_devices(filter="contains(deviceName,'FILI')", compliance_state="compliant")

    assert result.is_error
    assert "$filter=(contains(deviceName,'FILI')) and complianceState eq 'compliant'" in result.content
    assert "(HTTP 400): Invalid filter clause\n" in result.content
    assert result.content.endswith(
        "Hint: managedDevices can be filtered on deviceName, userPrincipalName, serialNumber, "
        "operatingSystem, complianceState, managementAgent, azureADDeviceId, lastSyncDateTime."
    )


@pytest.mark.asyncio
async def test_other_failures_keep_the_shared_wording(graph: FakeGraph) -> None:
    graph.failure = httpx.Response(
        403,
        json={"error": {"code": "Forbidden", "message": "Application is not authorized to perform this operation."}},
    )
    result = await _list_devices(search="LAPT")

    assert result.is_error
    assert result.content.startswith("Error: Microsoft Intune access denied while trying to list managed devices")
    assert "Hint:" not in result.content


@pytest.mark.asyncio
async def test_no_call_sends_the_advanced_query_header(graph: FakeGraph) -> None:
    executor = CallableToolExecutor()
    intune.build_tools("tok", executor)
    for arguments in ({"search": "LAPT"}, {}):
        await executor.execute_tool(ToolCall(id="c1", name="intune_list_devices", arguments=arguments))

    assert len(graph.requests) == 2
    assert all("ConsistencyLevel" not in request.headers for request in graph.requests)
    assert "$filter" not in graph.requests[-1].url.params


_A, _B, _UNKNOWN = "azureADDeviceId eq 'entra-0065'", "azureADDeviceId eq 'entra-0003'", "azureADDeviceId eq 'no'"
_BOTH = {"LAPT-FILI-0065", "DESK-FILI-0003"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        (f"{_A} or {_B}", _BOTH),
        (f"{_B} or {_A}", _BOTH),
        (f"({_A}) or ({_B})", _BOTH),
        (f"(({_A} or {_B}))", _BOTH),
        (f"{_UNKNOWN} or {_A}", {"LAPT-FILI-0065"}),
        (
            "userPrincipalName eq 'jane.smith@example.com' or userPrincipalName eq 'sean.o''brien@filigran.io'",
            {"LAPT-FILI-0065", "LAPT-FILI-0071", "O'BRIEN-PC"},
        ),
        (f"{_A} or operatingSystem eq 'macOS'", {"LAPT-FILI-0065", "LAPT-FILI-0071"}),
        ("deviceName eq 'DESK-FILI-0003' or deviceName eq 'LAPT-FILI-0065'", _BOTH),
        ("azureADDeviceId in ('entra-0065','entra-0003')", _BOTH),
        ("azureADDeviceId in ('entra-0065')", {"LAPT-FILI-0065"}),
    ],
)
async def test_an_or_returns_the_devices_of_every_clause(graph: FakeGraph, expression: str, expected: set[str]) -> None:
    result = await _list_devices(filter=expression)

    assert not result.is_error
    assert _device_names(result) == expected
    assert result.content.startswith(f"Found {len(expected)} device")
    assert all(" or " not in (sent or "") for sent in graph.filters)


@pytest.mark.asyncio
async def test_a_device_two_clauses_match_is_listed_once(graph: FakeGraph) -> None:
    result = await _list_devices(filter=f"{_A} or operatingSystem eq 'Windows'")

    assert result.content.startswith("Found 4 devices:")
    assert result.content.count("(ID: d-0065)") == 1


@pytest.mark.asyncio
async def test_another_criterion_applies_to_every_clause(graph: FakeGraph) -> None:
    result = await _list_devices(filter=f"{_A} or {_B}", compliance_state="noncompliant")

    assert _device_names(result) == {"DESK-FILI-0003"}
    assert graph.filters == [f"({clause}) and complianceState eq 'noncompliant'" for clause in (_A, _B)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("expression", "reason"),
    [
        (f"not ({_A} or {_B})", "name the wanted values with 'eq' or 'in' instead"),
        ("tags/any(t: t eq 'a' or t eq 'b')", "make one call per value"),
        ("deviceName in ('A' 'B')", "write the list as deviceName in ('A','B')"),
        # Joined to the other criteria as it is, this one would escape them.
        (f"{_A}) or ({_B}", "it cannot be read at ) or ("),
        ("deviceName eq 'A", "a quote is not closed"),
        (" or ".join(f"azureADDeviceId eq '{n}'" for n in range(21)), "at most 20"),
    ],
)
async def test_an_or_that_cannot_be_split_is_refused_before_the_call(
    graph: FakeGraph, expression: str, reason: str
) -> None:
    result = await _list_devices(filter=expression, compliance_state="compliant")

    assert result.is_error
    assert reason in result.content
    assert graph.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("criteria", [{}, {"operating_system": "macOS"}])
@pytest.mark.parametrize(
    "expression",
    [
        "complianceState ne 'compliant'",
        "complianceState NE 'compliant'",
        "operatingSystem eq 'macOS' and complianceState ne 'compliant'",
        "operatingSystem eq 'macOS' or complianceState ne 'compliant'",
        "(complianceState ne 'compliant')",
        "not (complianceState ne 'compliant')",
        "serialNumber ne 'X'",
        "lastSyncDateTime ne 2026-01-01T00:00:00Z",
    ],
)
async def test_ne_is_refused_before_the_call(graph: FakeGraph, expression: str, criteria: dict[str, str]) -> None:
    result = await _list_devices(filter=expression, **criteria)

    assert result.is_error
    assert "'ne' does not work on managed devices" in result.content
    assert "complianceState in ('noncompliant','inGracePeriod')" in result.content
    assert graph.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("deviceName eq 'a ne b'", set()),
        ("startswith(deviceName,'DESK')", {"DESK-FILI-0003", "DESK-FILI-0004"}),
        ("lastSyncDateTime lt 2026-02-01T00:00:00Z", {"DESK-FILI-0004"}),
    ],
)
async def test_a_filter_without_ne_is_still_sent_as_given(
    graph: FakeGraph, expression: str, expected: set[str]
) -> None:
    result = await _list_devices(filter=expression)

    assert not result.is_error
    assert graph.filters == [expression]
    assert _device_names(result) == expected


def test_the_filter_description_rules_out_ne_and_not() -> None:
    tools = {tool.name: tool for tool in intune.build_tools("tok", CallableToolExecutor())}
    description = tools["intune_list_devices"].input_schema["properties"]["filter"]["description"]

    assert "'ne' and 'not' do not work" in description


@pytest.mark.asyncio
@pytest.mark.parametrize("page_size", [1000, 1])
async def test_a_failed_request_answers_the_error_not_the_devices_read(graph: FakeGraph, page_size: int) -> None:
    graph.page_size, graph.fail_on = page_size, 2
    result = await _list_devices(filter="operatingSystem eq 'Windows' or operatingSystem eq 'macOS'")

    assert result.is_error
    assert "500" in result.content
    assert _device_names(result) == set()


@pytest.mark.asyncio
async def test_next_links_are_followed_up_to_top(graph: FakeGraph) -> None:
    graph.page_size = 2
    result = await _list_devices()

    assert result.content.startswith("Found 5 devices:")
    assert len(graph.requests) == 3


@pytest.mark.asyncio
async def test_a_list_cut_at_top_says_more_devices_match(graph: FakeGraph) -> None:
    split = await _list_devices(top=3, filter="operatingSystem eq 'macOS' or operatingSystem eq 'Windows'")
    assert split.content.startswith("Not the full list: more devices match than the 3 shown.")
    assert "raise top (up to 100)" in split.content
    assert "Found 3 devices:" in split.content

    linked = await _list_devices(top=2)
    assert "more devices may match than the 2 shown" in linked.content

    graph.send_links = False
    unlinked = await _list_devices(top=2)
    assert "more devices may match than the 2 shown" in unlinked.content

    whole = await _list_devices(top=6)
    assert whole.content.startswith("Found 5 devices:")


@pytest.mark.asyncio
async def test_a_next_link_to_another_address_is_not_followed(graph: FakeGraph) -> None:
    graph.page_size, graph.next_link = 2, "https://example.com/v1.0/deviceManagement/managedDevices"
    result = await _list_devices()

    assert len(graph.requests) == 1
    assert "more devices may match than the 2 shown" in result.content


async def _overview() -> ToolResult:
    executor = CallableToolExecutor()
    intune.build_tools("tok", executor)
    return await executor.execute_tool(ToolCall(id="c1", name="intune_compliance_overview", arguments={}))


@pytest.mark.asyncio
async def test_the_compliance_overview_counts_every_page(graph: FakeGraph) -> None:
    graph.page_size = 2
    result = await _overview()

    assert result.content.startswith("Compliance Overview (5 devices):")
    assert "noncompliant: 3 (60.0%)" in result.content
    assert len(graph.requests) == 3


@pytest.mark.asyncio
async def test_the_compliance_overview_says_when_it_is_partial(graph: FakeGraph) -> None:
    graph.devices = [{**DEVICES[0], "id": f"d-{n}"} for n in range(1200)]
    graph.send_links = False
    result = await _overview()

    assert result.content.startswith("Compliance Overview (999 devices read, partial):")
    assert "not fleet totals" in result.content

    graph.devices, graph.send_links, graph.fail_on = DEVICES, True, len(graph.requests) + 2
    graph.page_size = 2
    failed = await _overview()
    assert failed.is_error
    assert "Compliance Overview" not in failed.content


def test_graph_error_message_falls_back_to_the_body() -> None:
    html = httpx.Response(400, text="<html>Bad Request</html>")
    assert intune._graph_error_message(html) == "<html>Bad Request</html>"

    envelope = httpx.Response(400, json={"error": {"code": "BadRequest", "message": "Nope"}})
    assert intune._graph_error_message(envelope) == "Nope"

    long = httpx.Response(400, json={"error": {"code": "BadRequest", "message": "x" * 2000}})
    assert intune._graph_error_message(long) == "x" * 500
