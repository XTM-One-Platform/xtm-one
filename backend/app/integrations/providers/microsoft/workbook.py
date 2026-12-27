"""Excel workbooks edited in place: the Graph workbook API on a OneDrive / SharePoint ``.xlsx``.

A whole-file upload is refused with HTTP 423 while a person has the workbook
open in Excel (the co-authoring lock). The workbook API (``/workbook/...``)
writes into the open workbook instead: the person sees the change live. Every
write runs in a persistent workbook session the call opens and closes, and is
read back from Graph before it is reported.

The file is addressed as the drive upkeep tools do (``url``, or ``item_path``
with ``site_id``). Cell text, sheet and table names come from the workbook's
authors, so they reach the model inside a quarantine block.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import quote as _url_encode

from app.integrations.http import AutoRefreshClient
from app.services.content_safety import single_line, wrap_untrusted
from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects, ToolEffects

from ._common import _PROVIDER, MicrosoftContext
from ._drive import _WORKBOOK_EXTS, _is_folder
from .drive_ops import _LOCATION_PROPS, _Item, locate_drive_item

#: Cells a read shows at most (rows x columns), so a large sheet never floods the context.
_MAX_READ_ROWS = 100
_MAX_READ_COLS = 30
#: Cells one write may set: Graph refuses large payloads, and a larger block is several calls.
_MAX_WRITE_CELLS = 20_000
_MAX_TABLE_ROWS = 500
_SESSION_HEADER = "workbook-session-id"
_SOURCE = "Microsoft Excel workbook"
_CELL_RE = re.compile(r"^\$?([A-Za-z]{1,3})\$?([0-9]{1,7})$")
_CLEAR_MODES = {"contents": "Contents", "formats": "Formats", "all": "All"}


def _column_index(letters: str) -> int:
    """``A`` -> 1, ``AA`` -> 27."""
    index = 0
    for char in letters.upper():
        index = index * 26 + (ord(char) - ord("A") + 1)
    return index


def _column_letters(index: int) -> str:
    """1 -> ``A``, 27 -> ``AA``."""
    letters = ""
    while index > 0:
        index, rest = divmod(index - 1, 26)
        letters = chr(ord("A") + rest) + letters
    return letters


def _parse_cell(cell: str) -> tuple[int, int] | None:
    """``B3`` -> (column 2, row 3), ``None`` when it is not one cell address."""
    match = _CELL_RE.match((cell or "").strip())
    if not match:
        return None
    return _column_index(match.group(1)), int(match.group(2))


def _clean_address(address: str) -> tuple[str, str | None]:
    """A cell or ``A1:C9`` range address, upper-cased, or the refusal."""
    parts = [part.strip() for part in (address or "").split(":")]
    if not 1 <= len(parts) <= 2 or any(_parse_cell(part) is None for part in parts):
        return "", "Error: give the range as a cell address such as 'B2' or a range such as 'A1:D20'."
    return ":".join(part.replace("$", "").upper() for part in parts), None


def _block_address(start_cell: str, rows: int, cols: int) -> tuple[str, str | None]:
    """The address of a *rows* x *cols* block whose top-left cell is *start_cell*."""
    start = _parse_cell(start_cell)
    if start is None:
        return "", "Error: start_cell is one cell address such as 'A1'."
    col, row = start
    end = f"{_column_letters(col + cols - 1)}{row + rows - 1}"
    first = f"{_column_letters(col)}{row}"
    return (first if (rows, cols) == (1, 1) else f"{first}:{end}"), None


def _grid(values: Any) -> tuple[list[list[Any]], str | None]:
    """*values* as a rectangular list of rows (short rows padded with null), or the refusal."""
    if not isinstance(values, list) or not values:
        return [], 'Error: values is a list of rows, each a list of cells, e.g. [["Month", "Cost"], ["Jan", 12.5]].'
    rows = [row if isinstance(row, list) else [row] for row in values]
    width = max(len(row) for row in rows)
    if width == 0:
        return [], "Error: values holds no cell."
    if len(rows) * width > _MAX_WRITE_CELLS:
        return [], f"Error: {len(rows) * width} cells is over the {_MAX_WRITE_CELLS} of one write; split the block."
    for row in rows:
        for cell in row:
            if cell is not None and not isinstance(cell, (str, int, float, bool)):
                return [], "Error: a cell is text, a number, true / false, or null (left as it is)."
    return [row + [None] * (width - len(row)) for row in rows], None


def _is_formula(cell: Any) -> bool:
    return isinstance(cell, str) and cell.startswith("=")


def _same(expected: Any, values_cell: Any, formula_cell: Any, text_cell: Any = None) -> bool:
    """Whether a cell read back holds what was written (a null written is not checked).

    Excel normalises what it stores: a formula reads back upper-cased outside its
    strings (``=sum(a1)`` -> ``=SUM(A1)``), and a text it recognises is stored as a
    number or a date serial (``2026-01-05``, ``12%``); such a cell counts as written
    when its formula, value or displayed text matches.
    """
    if expected is None:
        return True
    if _is_formula(expected):
        return _formula_key(formula_cell) == _formula_key(expected)
    if isinstance(expected, str) and (
        _formula_key(formula_cell) == _formula_key(expected) or str(text_cell or "") == expected
    ):
        return True
    if isinstance(expected, str) and values_cell is not None and not isinstance(values_cell, str):
        try:
            return float(expected.replace(",", "")) == float(values_cell)
        except ValueError:
            pass
    if isinstance(expected, bool):
        return values_cell is expected or str(values_cell).lower() == str(expected).lower()
    if isinstance(expected, (int, float)):
        try:
            return abs(float(values_cell) - float(expected)) <= 1e-9 * max(1.0, abs(float(expected)))
        except (TypeError, ValueError):
            return False
    return str(values_cell if values_cell is not None else "") == str(expected)


def _formula_key(cell: Any) -> str:
    """A formula compared without spaces and case, its quoted strings kept as written."""
    parts = str(cell if cell is not None else "").split('"')
    return '"'.join(part if i % 2 else part.replace(" ", "").upper() for i, part in enumerate(parts))


def _tsv(rows: list[list[Any]]) -> list[str]:
    shown = rows[:_MAX_READ_ROWS]
    return [
        "\t".join(single_line(str(cell if cell is not None else "")) for cell in row[:_MAX_READ_COLS]) for row in shown
    ]


def _sheet_ref(worksheet: str) -> tuple[str, str | None]:
    name = (worksheet or "").strip()
    if not name:
        return "", "Error: give the worksheet's name (list_microsoft_workbook_sheets lists them)."
    return f"worksheets/{_url_encode(name, safe='')}", None


def register(ctx: MicrosoftContext, executor: CallableToolExecutor) -> list[ToolDefinition]:
    """Register the workbook tools on *executor* and return their definitions."""

    async def _workbook(
        client: AutoRefreshClient, url: str, item_path: str, site_id: str
    ) -> tuple[_Item | None, str | None]:
        item, err = await locate_drive_item(ctx, client, url, item_path, site_id)
        if err or item is None:
            return None, err or "Error: item not found."
        if _is_folder(item.meta) or not item.name.lower().endswith(_WORKBOOK_EXTS):
            return None, (
                "Error: the workbook tools open an Excel workbook (.xlsx or .xlsm) only; that item is "
                "not one, so nothing was changed."
            )
        return item, None

    @asynccontextmanager
    async def _session(client: AutoRefreshClient, item: _Item) -> AsyncIterator[dict[str, str]]:
        """Headers of a persistent workbook session, closed on the way out.

        A workbook Graph cannot open a session on is still written without one
        (Graph accepts sessionless calls): the session only batches the writes.
        """
        resp, _err = await ctx.request(
            client,
            "post",
            f"{item.item_base}/workbook/createSession",
            _PROVIDER,
            "open a workbook session",
            json={"persistChanges": True},
        )
        session_id = str(((resp.json() or {}) if resp is not None else {}).get("id") or "")
        headers = {_SESSION_HEADER: session_id} if session_id else {}
        try:
            yield headers
        finally:
            if session_id:
                await ctx.request(
                    client,
                    "post",
                    f"{item.item_base}/workbook/closeSession",
                    _PROVIDER,
                    "close the workbook session",
                    headers=headers,
                )

    async def _read_back(
        client: AutoRefreshClient, item: _Item, sheet: str, address: str, headers: dict[str, str]
    ) -> tuple[dict[str, Any] | None, str | None]:
        resp, err = await ctx.request(
            client,
            "get",
            f"{item.item_base}/workbook/{sheet}/range(address='{address}')",
            _PROVIDER,
            "read the range back",
            params={"$select": "address,values,formulas,text,numberFormat"},
            headers=headers or None,
        )
        if err or resp is None:
            return None, err or "Error: Microsoft Graph returned nothing for the range."
        return resp.json() or {}, None

    def _facts(item: _Item, lines: list[str]) -> str:
        return wrap_untrusted(
            "\n".join([f"Workbook: {single_line(item.name)}", *lines, f"Web URL: {item.meta.get('webUrl') or ''}"]),
            source=_SOURCE,
        )

    async def list_microsoft_workbook_sheets(url: str = "", item_path: str = "", site_id: str = "") -> str:
        """The worksheets of a workbook with their used range, and its tables."""
        async with ctx.client() as client:
            item, err = await _workbook(client, url, item_path, site_id)
            if err or item is None:
                return err or "Error: item not found."
            sheets, err = await ctx.collect_all(
                client,
                f"{item.item_base}/workbook/worksheets",
                "list the worksheets",
                params={"$select": "id,name,position,visibility"},
            )
            if err:
                return err
            lines: list[str] = []
            for sheet in sorted(sheets, key=lambda s: s.get("position", 0)):
                name = str(sheet.get("name") or "")
                used, _used_err = await ctx.request(
                    client,
                    "get",
                    f"{item.item_base}/workbook/worksheets/{_url_encode(name, safe='')}/usedRange(valuesOnly=true)",
                    _PROVIDER,
                    "read the used range",
                    params={"$select": "address,rowCount,columnCount"},
                )
                shape = (used.json() or {}) if used is not None else {}
                address = str(shape.get("address") or "").split("!")[-1]
                hidden = "" if sheet.get("visibility") in (None, "Visible") else f", {sheet.get('visibility')}"
                lines.append(f"- {single_line(name)}: used range {address or 'empty'}{hidden}")
            tables, err = await ctx.collect_all(
                client, f"{item.item_base}/workbook/tables", "list the tables", params={"$select": "name,showHeaders"}
            )
            if err:
                return err
            lines += [f"- table {single_line(str(t.get('name') or ''))}" for t in tables]
        return f"The workbook holds {len(sheets)} worksheet(s) and {len(tables)} table(s).\n" + _facts(item, lines)

    async def read_microsoft_workbook_range(
        worksheet: str, address: str = "", url: str = "", item_path: str = "", site_id: str = "", formulas: bool = False
    ) -> str:
        """Values (or formulas) and number formats of a range, or of the sheet's used range."""
        sheet, err = _sheet_ref(worksheet)
        if err:
            return err
        target = "usedRange(valuesOnly=true)"
        if (address or "").strip():
            clean, err = _clean_address(address)
            if err:
                return err
            target = f"range(address='{clean}')"
        async with ctx.client() as client:
            item, err = await _workbook(client, url, item_path, site_id)
            if err or item is None:
                return err or "Error: item not found."
            # 1. The shape alone (no cells), so a huge range is never downloaded whole.
            shape_resp, err = await ctx.request(
                client,
                "get",
                f"{item.item_base}/workbook/{sheet}/{target}",
                _PROVIDER,
                "read the range shape",
                params={"$select": "address,rowCount,columnCount"},
            )
            if err or shape_resp is None:
                return err or "Error: Microsoft Graph returned nothing for the range."
            shape = shape_resp.json() or {}
            row_count, col_count = int(shape.get("rowCount") or 0), int(shape.get("columnCount") or 0)
            full = str(shape.get("address") or "").split("!")[-1]
            if not row_count or not col_count or not full:
                return "The range is empty.\n" + _facts(item, [f"Range: {full or 'empty'}"])
            # 2. Only the window shown: its top-left corner and at most the cap.
            window, err = _block_address(
                full.split(":")[0], min(row_count, _MAX_READ_ROWS), min(col_count, _MAX_READ_COLS)
            )
            if err:
                return err
            resp, err = await ctx.request(
                client,
                "get",
                f"{item.item_base}/workbook/{sheet}/range(address='{window}')",
                _PROVIDER,
                "read the range",
                params={"$select": "address,values,formulas,numberFormat"},
            )
            if err or resp is None:
                return err or "Error: Microsoft Graph returned nothing for the range."
        data = resp.json() or {}
        rows = data.get("formulas" if formulas else "values") or []
        cut = ""
        if row_count > _MAX_READ_ROWS or col_count > _MAX_READ_COLS:
            cut = f" (showing {min(row_count, _MAX_READ_ROWS)} of {row_count} rows, {min(col_count, _MAX_READ_COLS)} of {col_count} columns)"
        formats = sorted({str(f) for row in (data.get("numberFormat") or []) for f in row if f and f != "General"})
        lines = [f"Range: {full}{cut}", *_tsv(rows)]
        if formats:
            lines.append("Number formats used: " + ", ".join(formats[:10]))
        return f"Read {'formulas' if formulas else 'values'} of the range.\n" + _facts(item, lines)

    async def write_microsoft_workbook_range(
        worksheet: str,
        values: list[list[Any]],
        start_cell: str = "A1",
        number_format: str = "",
        url: str = "",
        item_path: str = "",
        site_id: str = "",
    ) -> str:
        """Write a block of values or formulas into an open workbook, then read it back."""
        sheet, err = _sheet_ref(worksheet)
        if err:
            return err
        grid, err = _grid(values)
        if err:
            return err
        address, err = _block_address(start_cell, len(grid), len(grid[0]))
        if err:
            return err
        has_formula = any(_is_formula(cell) for row in grid for cell in row)
        body: dict[str, Any] = {"formulas" if has_formula else "values": grid}
        if (number_format or "").strip():
            body["numberFormat"] = [[number_format.strip()] * len(grid[0]) for _ in grid]
        async with ctx.client() as client:
            item, err = await _workbook(client, url, item_path, site_id)
            if err or item is None:
                return err or "Error: item not found."
            async with _session(client, item) as headers:
                _resp, err = await ctx.request(
                    client,
                    "patch",
                    f"{item.item_base}/workbook/{sheet}/range(address='{address}')",
                    _PROVIDER,
                    "write the range",
                    json=body,
                    headers=headers or None,
                )
                if err:
                    return err
                after, err = await _read_back(client, item, sheet, address, headers)
            if err or after is None:
                return f"The write was accepted but not read back: {err}"
        got_values, got_formulas, got_text = (after.get(k) or [] for k in ("values", "formulas", "text"))

        def _at(grid_read: list[list[Any]], r: int, c: int) -> Any:
            return grid_read[r][c] if r < len(grid_read) and c < len(grid_read[r]) else None

        wrong = [
            f"{_column_letters((_parse_cell(start_cell) or (1, 1))[0] + c)}{(_parse_cell(start_cell) or (1, 1))[1] + r}"
            for r, row in enumerate(grid)
            for c, cell in enumerate(row)
            if not _same(
                cell,
                _at(got_values, r, c),
                _at(got_formulas, r, c),
                _at(got_text, r, c),
            )
        ]
        if wrong:
            return (
                f"Error: Microsoft Graph accepted the write of {address} but {len(wrong)} cell(s) read back "
                f"with another content: {', '.join(wrong[:20])}.\n" + _facts(item, [f"Range: {address}"])
            )
        return (
            f"Wrote {len(grid)} row(s) x {len(grid[0])} column(s) at {address} of the open workbook (no file "
            "replaced, so it works while the workbook is open in Excel); read back from Microsoft Graph: every "
            "cell matches.\n" + _facts(item, [f"Worksheet: {single_line(worksheet)}", f"Range: {address}"])
        )

    async def clear_microsoft_workbook_range(
        worksheet: str, address: str, apply_to: str = "contents", url: str = "", item_path: str = "", site_id: str = ""
    ) -> str:
        """Clear the contents, the formats or both of a range, then read it back."""
        sheet, err = _sheet_ref(worksheet)
        if err:
            return err
        clean, err = _clean_address(address)
        if err:
            return err
        mode = _CLEAR_MODES.get((apply_to or "contents").strip().lower())
        if mode is None:
            return "Error: apply_to is contents, formats or all."
        async with ctx.client() as client:
            item, err = await _workbook(client, url, item_path, site_id)
            if err or item is None:
                return err or "Error: item not found."
            async with _session(client, item) as headers:
                _resp, err = await ctx.request(
                    client,
                    "post",
                    f"{item.item_base}/workbook/{sheet}/range(address='{clean}')/clear",
                    _PROVIDER,
                    "clear the range",
                    json={"applyTo": mode},
                    headers=headers or None,
                )
                if err:
                    return err
                after, err = await _read_back(client, item, sheet, clean, headers)
            if err or after is None:
                return f"The clear was accepted but not read back: {err}"
        if mode != "Formats" and any(cell not in ("", None) for row in after.get("values") or [] for cell in row):
            return f"Error: Microsoft Graph accepted the clear of {clean} but the range still holds values."
        return f"Cleared the {mode.lower()} of {clean}; read back from Microsoft Graph.\n" + _facts(
            item, [f"Worksheet: {single_line(worksheet)}", f"Range: {clean}"]
        )

    async def manage_microsoft_workbook_sheet(
        action: str, worksheet: str, new_name: str = "", url: str = "", item_path: str = "", site_id: str = ""
    ) -> str:
        """Add, rename or delete a worksheet of an open workbook, then read the sheet list back."""
        verb = (action or "").strip().lower()
        name = (worksheet or "").strip()
        if verb not in {"add", "rename", "delete"}:
            return "Error: action is add, rename or delete."
        if not name:
            return "Error: give the worksheet's name."
        target = (new_name or "").strip()
        if verb == "rename" and not target:
            return "Error: rename needs new_name."
        async with ctx.client() as client:
            item, err = await _workbook(client, url, item_path, site_id)
            if err or item is None:
                return err or "Error: item not found."
            ref = f"{item.item_base}/workbook/worksheets/{_url_encode(name, safe='')}"
            async with _session(client, item) as headers:
                if verb == "add":
                    _resp, err = await ctx.request(
                        client,
                        "post",
                        f"{item.item_base}/workbook/worksheets/add",
                        _PROVIDER,
                        "add the worksheet",
                        json={"name": name},
                        headers=headers or None,
                    )
                elif verb == "rename":
                    _resp, err = await ctx.request(
                        client,
                        "patch",
                        ref,
                        _PROVIDER,
                        "rename the worksheet",
                        json={"name": target},
                        headers=headers or None,
                    )
                else:
                    _resp, err = await ctx.request(
                        client, "delete", ref, _PROVIDER, "delete the worksheet", headers=headers or None
                    )
                if err:
                    return err
                sheets, err = await ctx.collect_all(
                    client,
                    f"{item.item_base}/workbook/worksheets",
                    "read the worksheets back",
                    params={"$select": "name"},
                )
            if err:
                return f"The change was accepted but not read back: {err}"
        names = {str(s.get("name") or "") for s in sheets}
        expected_present = {"add": name, "rename": target}.get(verb)
        gone = {"rename": name, "delete": name}.get(verb)
        if (expected_present and expected_present not in names) or (gone and gone in names):
            return f"Error: Microsoft Graph accepted the {verb} but the worksheet list does not show it."
        done = {"add": "Added", "rename": "Renamed", "delete": "Deleted"}[verb]
        return f"{done} the worksheet; read back from Microsoft Graph.\n" + _facts(
            item, [f"Worksheets now: {', '.join(single_line(n) for n in sorted(names))}"]
        )

    async def add_microsoft_workbook_table_rows(
        table: str, values: list[list[Any]], url: str = "", item_path: str = "", site_id: str = ""
    ) -> str:
        """Append rows to a table of an open workbook, then read the last one back."""
        name = (table or "").strip()
        if not name:
            return "Error: give the table's name (list_microsoft_workbook_sheets lists them)."
        grid, err = _grid(values)
        if err:
            return err
        if len(grid) > _MAX_TABLE_ROWS:
            return f"Error: {len(grid)} rows is over the {_MAX_TABLE_ROWS} of one call; split them."
        table_base_suffix = f"workbook/tables/{_url_encode(name, safe='')}"
        async with ctx.client() as client:
            item, err = await _workbook(client, url, item_path, site_id)
            if err or item is None:
                return err or "Error: item not found."
            async with _session(client, item) as headers:
                resp, err = await ctx.request(
                    client,
                    "post",
                    f"{item.item_base}/{table_base_suffix}/rows/add",
                    _PROVIDER,
                    "add the table rows",
                    json={"index": None, "values": grid},
                    headers=headers or None,
                )
                if err or resp is None:
                    return err or "Error: Microsoft Graph returned nothing for the added rows."
                first = int((resp.json() or {}).get("index") or 0)
                last = first + len(grid) - 1
                back, err = await ctx.request(
                    client,
                    "get",
                    f"{item.item_base}/{table_base_suffix}/rows/itemAt(index={last})",
                    _PROVIDER,
                    "read the last added row back",
                    headers=headers or None,
                )
            if err or back is None:
                return f"The rows were accepted but not read back: {err}"
        got = ((back.json() or {}).get("values") or [[]])[0]
        if any(
            not _same(cell, got[i] if i < len(got) else None, None)
            for i, cell in enumerate(grid[-1])
            if not _is_formula(cell)
        ):
            return "Error: Microsoft Graph accepted the rows but the last one reads back with another content."
        return (
            f"Added {len(grid)} row(s) to the table (rows {first} to {last}); the last one read back matches.\n"
            + _facts(item, [f"Table: {single_line(name)}"])
        )

    executor.register("list_microsoft_workbook_sheets", list_microsoft_workbook_sheets)
    executor.register("read_microsoft_workbook_range", read_microsoft_workbook_range)
    executor.register("write_microsoft_workbook_range", write_microsoft_workbook_range)
    executor.register("clear_microsoft_workbook_range", clear_microsoft_workbook_range)
    executor.register("manage_microsoft_workbook_sheet", manage_microsoft_workbook_sheet)
    executor.register("add_microsoft_workbook_table_rows", add_microsoft_workbook_table_rows)

    worksheet_prop = {"type": "string", "description": "The worksheet's name"}
    cell = {"type": ["string", "number", "boolean", "null"]}
    rows_prop = {
        "type": "array",
        "items": {"type": "array", "items": cell},
        "description": "Rows of cells; a text starting with '=' is a formula, null leaves a cell as it is",
    }

    def _tool(
        name: str, description: str, properties: dict[str, Any], required: list[str], effects: ToolEffects | None = None
    ) -> ToolDefinition:
        return ToolDefinition(
            name=name,
            effects=effects,
            description=description,
            input_schema={
                "type": "object",
                "properties": {**properties, **_LOCATION_PROPS},
                "required": required,
            },
            source="integration:microsoft",
            priority=2,
        )

    return [
        _tool(
            "list_microsoft_workbook_sheets",
            "List the worksheets (used range, visibility) and tables of an Excel workbook on OneDrive / SharePoint.",
            {},
            [],
            effects=Effects.READ,
        ),
        _tool(
            "read_microsoft_workbook_range",
            "Read a range (or the used range) of an Excel workbook sheet: values, or formulas=true, and number formats.",
            {
                "worksheet": worksheet_prop,
                "address": {
                    "type": "string",
                    "default": "",
                    "description": "Range such as 'A1:F40'; empty = used range",
                },
                "formulas": {"type": "boolean", "default": False, "description": "Show the formulas instead of values"},
            },
            ["worksheet"],
            effects=Effects.READ,
        ),
        _tool(
            "write_microsoft_workbook_range",
            "Write values or formulas into an Excel workbook in place, even while it is open in Excel; read back.",
            {
                "worksheet": worksheet_prop,
                "values": rows_prop,
                "start_cell": {"type": "string", "default": "A1", "description": "Top-left cell of the block"},
                "number_format": {
                    "type": "string",
                    "default": "",
                    "description": "Optional Excel number format for the block, e.g. '#,##0.00' or 'yyyy-mm-dd'",
                },
            },
            ["worksheet", "values"],
            effects=Effects.CHANGES,
        ),
        _tool(
            "clear_microsoft_workbook_range",
            "Clear the contents, formats or both of a range of an Excel workbook in place; read back.",
            {
                "worksheet": worksheet_prop,
                "address": {"type": "string", "description": "Range such as 'A2:F200'"},
                "apply_to": {"type": "string", "enum": ["contents", "formats", "all"], "default": "contents"},
            },
            ["worksheet", "address"],
            effects=Effects.ASKS,
        ),
        _tool(
            "manage_microsoft_workbook_sheet",
            "Add, rename or delete a worksheet of an Excel workbook in place; read back.",
            {
                "action": {"type": "string", "enum": ["add", "rename", "delete"]},
                "worksheet": worksheet_prop,
                "new_name": {"type": "string", "default": "", "description": "With rename: the new name"},
            },
            ["action", "worksheet"],
            effects=Effects.CHANGES,
        ),
        _tool(
            "add_microsoft_workbook_table_rows",
            "Append rows to a table of an Excel workbook in place; the last row is read back.",
            {
                "table": {"type": "string", "description": "The table's name"},
                "values": rows_prop,
            },
            ["table", "values"],
            effects=Effects.ADDS,
        ),
    ]
