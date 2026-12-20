"""``upload_notion_file`` sizes and places an image at upload time (#6361).

Notion has no width or alignment on an image block, but a ``column`` takes
``width_ratio``: a sized image is the image in one column of a
``column_list``, empty spacer columns taking the rest of the row. These tests
pin the payload sent, the read-back stated in the result, the refusals, and
that a call without the new arguments is unchanged.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.integrations.providers import notion
from app.integrations.providers.notion._common import _NOTION_ALIGNMENT_NOTE
from app.integrations.providers.notion.files import _image_column_ratios, _parse_image_width
from app.llm.base import FileRef
from app.services.integration_tools import _SafeIntegrationExecutor
from app.tools.base import FileContext, ToolCall, ToolResult

_SAFE_REQUEST = "app.integrations.providers.notion._common.safe_request"


def _ok(payload: dict[str, Any]) -> tuple[httpx.Response, None]:
    return (httpx.Response(200, json=payload), None)


def _executor_with_file(data: bytes, filename: str, content_type: str) -> _SafeIntegrationExecutor:
    executor = _SafeIntegrationExecutor()
    notion.build_tools("dummy-token", executor)
    fc = FileContext()
    fc.add(FileRef.from_bytes(data, filename, content_type, file_id="file-1"))
    executor.file_context = fc
    return executor


async def _upload(executor: _SafeIntegrationExecutor, **arguments: Any) -> ToolResult:
    return await executor.execute_tool(ToolCall(id="up1", name="upload_notion_file", arguments=arguments))


def _columns_read_back(ratios: list[float]) -> tuple[httpx.Response, None]:
    return _ok(
        {"results": [{"id": f"col-{i}", "type": "column", "column": {"width_ratio": r}} for i, r in enumerate(ratios)]}
    )


# ── Pure helpers ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("width", "expected"),
    [
        ("", None),
        ("half", 0.5),
        ("Third", 1 / 3),
        ("two-thirds", 2 / 3),
        ("full", 1.0),
        ("70", 0.7),
        ("45%", 0.45),
        ("100", 1.0),
    ],
)
def test_parse_image_width_accepts_names_and_percentages(width: str, expected: float | None) -> None:
    fraction, err = _parse_image_width(width)
    assert err is None
    assert fraction == pytest.approx(expected) if expected is not None else fraction is None


@pytest.mark.parametrize("width", ["wide", "10", "99", "0", "-5"])
def test_parse_image_width_refuses_out_of_range(width: str) -> None:
    fraction, err = _parse_image_width(width)
    assert fraction is None
    assert err is not None and "Nothing has been uploaded" in err


@pytest.mark.parametrize("align", ["left", "center", "right"])
@pytest.mark.parametrize("fraction", [0.5, 1 / 3, 2 / 3, 0.7])
def test_column_ratios_sum_to_one_and_place_the_image(fraction: float, align: str) -> None:
    columns = _image_column_ratios(fraction, align)
    assert sum(ratio for _, ratio in columns) == pytest.approx(1, abs=1e-9)
    kinds = [kind for kind, _ in columns]
    assert (
        kinds
        == {"left": ["image", "spacer"], "right": ["spacer", "image"], "center": ["spacer", "image", "spacer"]}[align]
    )
    image_ratio = next(ratio for kind, ratio in columns if kind == "image")
    assert image_ratio == pytest.approx(fraction, abs=1e-3)


# ── The upload ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_half_centred_image_is_sent_in_three_columns_and_read_back() -> None:
    executor = _executor_with_file(b"\x89PNG chart", "chart.png", "image/png")
    with patch(_SAFE_REQUEST, new_callable=AsyncMock) as mock_request:
        mock_request.side_effect = [
            _ok({"id": "fu-1", "status": "pending"}),
            _ok({"id": "fu-1", "status": "uploaded"}),
            _ok({"results": [{"id": "list-1", "type": "column_list"}]}),
            _columns_read_back([0.25, 0.5, 0.25]),
        ]
        result = await _upload(
            executor, page_id="page-1", file_id="file-1", width="half", align="center", caption="Spend"
        )

    assert not result.is_error, result.content
    sent = mock_request.call_args_list[2].kwargs["json"]["children"][0]
    assert sent["type"] == "column_list"
    columns = sent["column_list"]["children"]
    assert [c["column"]["width_ratio"] for c in columns] == [0.25, 0.5, 0.25]
    image = columns[1]["column"]["children"][0]
    assert image["type"] == "image"
    assert image["image"]["file_upload"] == {"id": "fu-1"}
    assert image["image"]["caption"][0]["text"]["content"] == "Spend"
    for spacer in (columns[0], columns[2]):
        assert spacer["column"]["children"] == [{"type": "paragraph", "paragraph": {"rich_text": []}}]
    # The read-back targets the created column list.
    assert mock_request.call_args_list[3].args[2].endswith("/blocks/list-1/children")
    assert "Layout applied (read back) in column list list-1: image at 50% of the page width, centred" in result.content
    assert "New block id: list-1" in result.content
    assert _NOTION_ALIGNMENT_NOTE not in result.content


@pytest.mark.asyncio
async def test_align_alone_sizes_the_image_at_seventy_percent_right() -> None:
    executor = _executor_with_file(b"\x89PNG chart", "chart.png", "image/png")
    with patch(_SAFE_REQUEST, new_callable=AsyncMock) as mock_request:
        mock_request.side_effect = [
            _ok({"id": "fu-1", "status": "pending"}),
            _ok({"id": "fu-1", "status": "uploaded"}),
            _ok({"results": [{"id": "list-1"}]}),
            _columns_read_back([0.3, 0.7]),
        ]
        result = await _upload(executor, page_id="page-1", file_id="file-1", align="right", after_block_id="h-1")

    assert not result.is_error, result.content
    body = mock_request.call_args_list[2].kwargs["json"]
    assert body["after"] == "h-1"
    assert [c["column"]["width_ratio"] for c in body["children"][0]["column_list"]["children"]] == [0.3, 0.7]
    assert "image at 70% of the page width, right" in result.content


@pytest.mark.asyncio
async def test_full_width_is_a_plain_image_block() -> None:
    executor = _executor_with_file(b"\x89PNG chart", "chart.png", "image/png")
    with patch(_SAFE_REQUEST, new_callable=AsyncMock) as mock_request:
        mock_request.side_effect = [
            _ok({"id": "fu-1", "status": "pending"}),
            _ok({"id": "fu-1", "status": "uploaded"}),
            _ok({"results": [{"id": "img-1"}]}),
        ]
        result = await _upload(executor, page_id="page-1", file_id="file-1", width="full", align="center")

    assert not result.is_error, result.content
    assert mock_request.call_count == 3
    assert mock_request.call_args_list[2].kwargs["json"]["children"][0]["type"] == "image"
    assert "Layout applied: full page width" in result.content


@pytest.mark.asyncio
async def test_read_back_failure_is_stated_not_hidden() -> None:
    executor = _executor_with_file(b"\x89PNG chart", "chart.png", "image/png")
    with patch(_SAFE_REQUEST, new_callable=AsyncMock) as mock_request:
        mock_request.side_effect = [
            _ok({"id": "fu-1", "status": "pending"}),
            _ok({"id": "fu-1", "status": "uploaded"}),
            _ok({"results": [{"id": "list-1"}]}),
            (None, "Error: Notion 500"),
        ]
        result = await _upload(executor, page_id="page-1", file_id="file-1", width="third", align="left")

    assert not result.is_error, result.content
    assert "the read-back of the stored widths failed" in result.content


@pytest.mark.asyncio
async def test_without_width_or_align_the_call_is_unchanged() -> None:
    executor = _executor_with_file(b"\x89PNG chart", "chart.png", "image/png")
    with patch(_SAFE_REQUEST, new_callable=AsyncMock) as mock_request:
        mock_request.side_effect = [
            _ok({"id": "fu-1", "status": "pending"}),
            _ok({"id": "fu-1", "status": "uploaded"}),
            _ok({"results": [{"id": "img-1"}]}),
        ]
        result = await _upload(executor, page_id="page-1", file_id="file-1")

    assert not result.is_error, result.content
    assert mock_request.call_count == 3
    assert mock_request.call_args_list[2].kwargs["json"]["children"][0]["type"] == "image"
    assert _NOTION_ALIGNMENT_NOTE in result.content


@pytest.mark.parametrize(
    ("arguments", "needle"),
    [
        ({"width": "half", "attach_as": "page_cover"}, "cannot be combined"),
        ({"align": "center", "property_name": "Files"}, "cannot be combined"),
        ({"width": "half", "block_type": "file"}, "image block only"),
        ({"align": "middle"}, "align must be one of"),
        ({"width": "huge"}, "width must be one of"),
    ],
)
@pytest.mark.asyncio
async def test_bad_sizing_is_refused_before_any_http_call(arguments: dict[str, str], needle: str) -> None:
    executor = _executor_with_file(b"\x89PNG chart", "chart.png", "image/png")
    with patch(_SAFE_REQUEST, new_callable=AsyncMock) as mock_request:
        result = await _upload(executor, page_id="page-1", file_id="file-1", **arguments)
    assert result.is_error
    assert needle in result.content
    mock_request.assert_not_called()


@pytest.mark.asyncio
async def test_sizing_a_pdf_is_refused_before_any_http_call() -> None:
    executor = _executor_with_file(b"%PDF-1.4", "report.pdf", "application/pdf")
    with patch(_SAFE_REQUEST, new_callable=AsyncMock) as mock_request:
        result = await _upload(executor, page_id="page-1", file_id="file-1", width="half")
    assert result.is_error
    assert "renders as a pdf block" in result.content
    mock_request.assert_not_called()


@pytest.mark.asyncio
async def test_alignment_refusal_points_to_align_and_width() -> None:
    executor = _executor_with_file(b"\x89PNG chart", "chart.png", "image/png")
    with patch(_SAFE_REQUEST, new_callable=AsyncMock) as mock_request:
        result = await _upload(executor, page_id="page-1", file_id="file-1", alignment="center")
    assert result.is_error
    assert "pass align (left, center, right) with width" in result.content
    mock_request.assert_not_called()


def test_schema_advertises_width_and_align_never_alignment() -> None:
    executor = _SafeIntegrationExecutor()
    definitions = {t.name: t for t in notion.build_tools("dummy-token", executor)}
    properties = definitions["upload_notion_file"].input_schema["properties"]
    assert "width" in properties
    assert properties["align"]["enum"] == ["left", "center", "right"]
    assert "alignment" not in properties
