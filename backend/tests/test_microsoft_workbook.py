"""Excel workbooks edited in place through the Graph workbook API (#6373).

The tools run against a fake Microsoft Graph served through
``httpx.MockTransport`` (documented response shapes, no network, no token).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from app.integrations import file_delivery
from app.integrations.providers import microsoft as ms
from app.integrations.providers.microsoft import workbook
from app.services.integration_read_only import withhold_write_tools
from app.services.tool_classification import infer_tool_type
from app.tools.base import CallableToolExecutor, ToolCall, ToolResult

DRIVE = "/v1.0/drives/D1"
ITEM = f"{DRIVE}/items/I1"
ME_ITEM = "/v1.0/me/drive/root:/Finance/Ledger.xlsx"
WRITES = (
    "write_microsoft_workbook_range",
    "clear_microsoft_workbook_range",
    "manage_microsoft_workbook_sheet",
    "add_microsoft_workbook_table_rows",
)
READS = ("list_microsoft_workbook_sheets", "read_microsoft_workbook_range")


class FakeGraph:
    def __init__(self) -> None:
        self.routes: list[tuple[str, str, Any]] = []
        self.requests: list[httpx.Request] = []

    def on(self, method: str, path: str, response: Any) -> None:
        self.routes.insert(0, (method.upper(), path, response))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        for method, path, response in self.routes:
            if request.method == method and request.url.path == path:
                answer: httpx.Response = response(request) if callable(response) else response
                return answer
        raise AssertionError(f"no fake route for {request.method} {request.url}")

    def calls(self, method: str, suffix: str = "") -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path.endswith(suffix)]


@pytest.fixture
def graph(monkeypatch: pytest.MonkeyPatch) -> FakeGraph:
    fake = FakeGraph()
    real_client = httpx.AsyncClient

    class _Client(real_client):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(fake)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)

    async def _public(url: str) -> str:
        return url

    monkeypatch.setattr(file_delivery, "validate_outbound_url_async", _public)
    return fake


def _json(payload: Any, status: int = 200) -> Callable[[httpx.Request], httpx.Response]:
    return lambda _request: httpx.Response(status, json=payload)


def _item(name: str = "Ledger.xlsx") -> dict[str, Any]:
    return {
        "id": "I1",
        "name": name,
        "size": 10,
        "file": {"mimeType": "x"},
        "webUrl": f"https://contoso.sharepoint.com/Finance/{name}",
        "parentReference": {"driveId": "D1", "id": "P1", "path": "/drives/D1/root:/Finance"},
    }


def _with_session(graph: FakeGraph, name: str = "Ledger.xlsx") -> None:
    graph.on("GET", ME_ITEM if name == "Ledger.xlsx" else f"/v1.0/me/drive/root:/Finance/{name}", _json(_item(name)))
    graph.on("POST", f"{ITEM}/workbook/createSession", _json({"id": "S1", "persistChanges": True}, 201))
    graph.on("POST", f"{ITEM}/workbook/closeSession", lambda _r: httpx.Response(204))


def _executor() -> CallableToolExecutor:
    executor = CallableToolExecutor()
    ms.build_tools("tok", executor)
    return executor


async def _call(name: str, **arguments: Any) -> ToolResult:
    return await _executor().execute_tool(ToolCall(id="c1", name=name, arguments=arguments))


# ── addressing helpers ────────────────────────────────────────────────────


def test_block_address_sizes_the_range_from_its_top_left_cell() -> None:
    assert workbook._block_address("B3", 2, 3) == ("B3:D4", None)
    assert workbook._block_address("Z1", 1, 2) == ("Z1:AA1", None)
    assert workbook._block_address("A1", 1, 1) == ("A1", None)
    assert workbook._block_address("nope", 1, 1)[1]


def test_clean_address_refuses_what_is_not_a_range() -> None:
    assert workbook._clean_address("$a$1:c9") == ("A1:C9", None)
    assert workbook._clean_address("Sheet1!A1")[1]


def test_grid_pads_short_rows_and_refuses_objects() -> None:
    grid, err = workbook._grid([["a", "b"], ["c"]])
    assert err is None and grid == [["a", "b"], ["c", None]]
    assert workbook._grid([[{"x": 1}]])[1]
    assert workbook._grid([])[1]


# ── write ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_write_patches_the_range_in_a_session_and_reads_it_back(graph: FakeGraph) -> None:
    _with_session(graph)
    stored: dict[str, Any] = {}
    target = f"{ITEM}/workbook/worksheets/Spend/range(address='B2:C3')"

    def _patch(request: httpx.Request) -> httpx.Response:
        stored.update(json.loads(request.content))
        return httpx.Response(200, json={})

    graph.on("PATCH", target, _patch)
    graph.on(
        "GET",
        target,
        lambda _r: httpx.Response(
            200,
            json={
                "address": "Spend!B2:C3",
                "values": [["Jan", 12.5], ["Feb", 25]],
                "formulas": [["Jan", 12.5], ["Feb", "=C2*2"]],
            },
        ),
    )

    result = await _call(
        "write_microsoft_workbook_range",
        item_path="Finance/Ledger.xlsx",
        worksheet="Spend",
        start_cell="B2",
        values=[["Jan", 12.5], ["Feb", "=C2*2"]],
        number_format="#,##0.00",
    )

    assert not result.is_error, result.content
    assert "every cell matches" in result.content
    assert stored["formulas"] == [["Jan", 12.5], ["Feb", "=C2*2"]]
    assert stored["numberFormat"] == [["#,##0.00", "#,##0.00"], ["#,##0.00", "#,##0.00"]]
    patch = graph.calls("PATCH")[0]
    assert patch.headers["workbook-session-id"] == "S1"
    assert graph.calls("POST", "/closeSession"), "the session is closed"
    assert not graph.calls("PUT"), "no whole-file upload"


@pytest.mark.asyncio
async def test_write_reports_cells_that_read_back_otherwise(graph: FakeGraph) -> None:
    _with_session(graph)
    target = f"{ITEM}/workbook/worksheets/Spend/range(address='A1:B1')"
    graph.on("PATCH", target, _json({}))
    graph.on("GET", target, _json({"values": [["Jan", 0]], "formulas": [["Jan", 0]]}))

    result = await _call(
        "write_microsoft_workbook_range", item_path="Finance/Ledger.xlsx", worksheet="Spend", values=[["Jan", 9]]
    )

    assert result.is_error
    assert "B1" in result.content
    assert graph.calls("POST", "/closeSession"), "the session is closed on the error path too"


@pytest.mark.asyncio
async def test_write_returns_the_graph_refusal_and_closes_the_session(graph: FakeGraph) -> None:
    _with_session(graph)
    target = f"{ITEM}/workbook/worksheets/Spend/range(address='A1')"
    graph.on("PATCH", target, _json({"error": {"code": "ItemNotFound", "message": "The worksheet is missing"}}, 404))

    result = await _call(
        "write_microsoft_workbook_range", item_path="Finance/Ledger.xlsx", worksheet="Spend", values=[["x"]]
    )

    assert result.is_error
    assert "worksheet is missing" in result.content
    assert graph.calls("POST", "/closeSession")


@pytest.mark.asyncio
async def test_a_file_that_is_not_a_workbook_is_refused(graph: FakeGraph) -> None:
    graph.on("GET", "/v1.0/me/drive/root:/Finance/Terms.docx", _json(_item("Terms.docx")))

    result = await _call(
        "write_microsoft_workbook_range", item_path="Finance/Terms.docx", worksheet="S", values=[["x"]]
    )

    assert result.is_error
    assert ".xlsx" in result.content
    assert not graph.calls("PATCH")


# ── clear, sheets, tables, reads ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_clear_posts_the_mode_and_reads_the_range_back(graph: FakeGraph) -> None:
    _with_session(graph)
    target = f"{ITEM}/workbook/worksheets/Spend/range(address='A2:C9')"
    graph.on("POST", f"{target}/clear", _json({}))
    graph.on("GET", target, _json({"values": [["", "", ""]]}))

    result = await _call(
        "clear_microsoft_workbook_range", item_path="Finance/Ledger.xlsx", worksheet="Spend", address="a2:c9"
    )

    assert not result.is_error, result.content
    assert json.loads(graph.calls("POST", "/clear")[0].content) == {"applyTo": "Contents"}


@pytest.mark.asyncio
async def test_manage_sheet_adds_renames_and_deletes(graph: FakeGraph) -> None:
    _with_session(graph)
    sheets = {"names": ["Spend"]}

    def _add(request: httpx.Request) -> httpx.Response:
        sheets["names"].append(json.loads(request.content)["name"])
        return httpx.Response(201, json={})

    def _rename(request: httpx.Request) -> httpx.Response:
        sheets["names"] = [json.loads(request.content)["name"] if n == "FY28" else n for n in sheets["names"]]
        return httpx.Response(200, json={})

    def _delete(_request: httpx.Request) -> httpx.Response:
        sheets["names"] = [n for n in sheets["names"] if n != "FY28 Q1"]
        return httpx.Response(204)

    graph.on("POST", f"{ITEM}/workbook/worksheets/add", _add)
    graph.on("PATCH", f"{ITEM}/workbook/worksheets/FY28", _rename)
    graph.on("DELETE", f"{ITEM}/workbook/worksheets/FY28 Q1", _delete)
    graph.on(
        "GET",
        f"{ITEM}/workbook/worksheets",
        lambda _r: httpx.Response(200, json={"value": [{"name": n} for n in sheets["names"]]}),
    )

    added = await _call(
        "manage_microsoft_workbook_sheet", item_path="Finance/Ledger.xlsx", action="add", worksheet="FY28"
    )
    renamed = await _call(
        "manage_microsoft_workbook_sheet",
        item_path="Finance/Ledger.xlsx",
        action="rename",
        worksheet="FY28",
        new_name="FY28 Q1",
    )
    deleted = await _call(
        "manage_microsoft_workbook_sheet", item_path="Finance/Ledger.xlsx", action="delete", worksheet="FY28 Q1"
    )

    assert not added.is_error and not renamed.is_error and not deleted.is_error, (added, renamed, deleted)
    assert sheets["names"] == ["Spend"]


@pytest.mark.asyncio
async def test_table_rows_are_appended_and_the_last_one_read_back(graph: FakeGraph) -> None:
    _with_session(graph)
    graph.on("POST", f"{ITEM}/workbook/tables/Ledger/rows/add", _json({"index": 7, "values": [["Mar", 3]]}, 201))
    graph.on("GET", f"{ITEM}/workbook/tables/Ledger/rows/itemAt(index=8)", _json({"values": [["Apr", 4]]}))

    result = await _call(
        "add_microsoft_workbook_table_rows",
        item_path="Finance/Ledger.xlsx",
        table="Ledger",
        values=[["Mar", 3], ["Apr", 4]],
    )

    assert not result.is_error, result.content
    assert "rows 7 to 8" in result.content


def _read_route(shape: dict[str, Any], cells: dict[str, Any]) -> Callable[[httpx.Request], httpx.Response]:
    """One range URL answered as its shape or its cells, by the ``$select`` asked."""
    return lambda r: httpx.Response(200, json=cells if "values" in r.url.params.get("$select", "") else shape)


@pytest.mark.asyncio
async def test_read_range_quarantines_the_cells(graph: FakeGraph) -> None:
    graph.on("GET", ME_ITEM, _json(_item()))
    graph.on(
        "GET",
        f"{ITEM}/workbook/worksheets/Spend/range(address='A1:B2')",
        _read_route(
            {"address": "Spend!A1:B2", "rowCount": 2, "columnCount": 2},
            {"address": "Spend!A1:B2", "values": [["Month", "Cost"], ["Jan", 12]]},
        ),
    )

    result = await _call(
        "read_microsoft_workbook_range", item_path="Finance/Ledger.xlsx", worksheet="Spend", address="A1:B2"
    )

    assert not result.is_error, result.content
    assert "Month\tCost" in result.content
    assert "UNTRUSTED" in result.content


@pytest.mark.asyncio
async def test_a_locked_upload_points_at_the_workbook_tools(graph: FakeGraph, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.integrations.providers.microsoft import files

    async def _resolved(_file_id: str, _ctx: Any) -> tuple[tuple[bytes, str, str], None]:
        return (b"xlsx", "Ledger.xlsx", "application/octet-stream"), None

    monkeypatch.setattr(files, "_resolve_platform_file", _resolved)
    graph.on(
        "PUT",
        "/v1.0/me/drive/root:/Finance/Ledger.xlsx:/content",
        _json(
            {"error": {"code": "resourceLocked", "message": "The resource you are attempting to access is locked"}}, 423
        ),
    )

    result = await _call("upload_microsoft_drive_file", file_id="f1", folder="Finance")

    assert result.is_error
    assert "write_microsoft_workbook_range" in result.content


@pytest.mark.asyncio
async def test_a_huge_range_downloads_only_the_window_shown(graph: FakeGraph) -> None:
    graph.on("GET", ME_ITEM, _json(_item()))
    graph.on(
        "GET",
        f"{ITEM}/workbook/worksheets/Spend/usedRange(valuesOnly=true)",
        _json({"address": "Spend!B2:AZ200001", "rowCount": 200000, "columnCount": 51}),
    )
    graph.on(
        "GET",
        f"{ITEM}/workbook/worksheets/Spend/range(address='B2:AE101')",
        _json({"address": "Spend!B2:AE101", "values": [["x"] * 30] * 100}),
    )

    result = await _call("read_microsoft_workbook_range", item_path="Finance/Ledger.xlsx", worksheet="Spend")

    assert not result.is_error, result.content
    assert "showing 100 of 200000 rows, 30 of 51 columns" in result.content
    used = [r for r in graph.requests if "usedRange" in r.url.path]
    assert used and all("values" not in r.url.params.get("$select", "") for r in used)


def test_read_back_accepts_what_excel_normalises() -> None:
    assert workbook._same("=sum(a1:a3)", 6, "=SUM(A1:A3)")
    assert workbook._same('=IF(A1="ok",1,0)', 1, '=IF(A1="ok",1,0)')
    assert not workbook._same('=IF(A1="ok",1,0)', 1, '=IF(A1="OK",1,0)')
    assert workbook._same("2026-01-05", 46027, 46027, "2026-01-05")
    assert workbook._same("1,250", 1250, 1250, "1250")
    assert not workbook._same("Jan", "Feb", "Feb", "Feb")


# ── classification ────────────────────────────────────────────────────────


@pytest.mark.parametrize("tool", WRITES)
def test_every_workbook_write_is_classified_as_a_write(tool: str) -> None:
    assert infer_tool_type(tool) == "write"


@pytest.mark.parametrize("tool", READS)
def test_the_workbook_reads_are_reads(tool: str) -> None:
    assert infer_tool_type(tool) == "read"


def test_a_read_only_binding_withholds_the_workbook_writes() -> None:
    executor = CallableToolExecutor()
    names = {
        d.name for d in withhold_write_tools(ms.build_tools("tok", executor), executor, integration_label="Microsoft")
    }
    assert not names & set(WRITES)
    assert set(READS) <= names
