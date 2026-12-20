"""Notion database views and inline databases (issue #6347).

Recorded Views API payloads (API 2025-09-03, shapes of the official
notion-sdk-js ``views`` endpoints) replay the acceptance scenario: an inline
database on a page, a board grouped by a select, a column chart of a number
summed by week, and the read-back listing the views.
"""

from typing import Any
from unittest.mock import patch

import httpx
import pytest

from app.integrations.providers.notion import build_tools
from app.services.integration_tools import _SafeIntegrationExecutor

PAGE = "43c8fce1-7f2a-8055-b631-c759ec6e002c"
DB = "11111111-2222-3333-4444-555555555555"
DS = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

SCHEMA = {
    "object": "data_source",
    "id": DS,
    "properties": {
        "Name": {"id": "title", "type": "title"},
        "Team": {"id": "Tm%3D", "type": "select"},
        "Amount": {"id": "Am%40", "type": "number"},
        "Date": {"id": "Dt%3F", "type": "date"},
    },
}

DEFAULT_VIEW = {"object": "view", "id": "view-default", "name": "Default view", "type": "table", "data_source_id": DS}


class FakeNotion:
    """A recorded Notion API: answers by method and path, keeps every call."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.views: dict[str, dict] = {"view-default": dict(DEFAULT_VIEW)}

    async def __call__(self, _client: Any, method: str, url: str, _provider: str, _action: str, **kwargs: Any):
        self.calls.append({"method": method, "url": url, **kwargs})
        path = url.split("/v1", 1)[1]
        ok = lambda payload: (httpx.Response(200, json=payload), None)  # noqa: E731
        if method == "post" and path == "/databases":
            body = kwargs["json"]
            return ok(
                {
                    "object": "database",
                    "id": DB,
                    "url": f"https://www.notion.so/{DB.replace('-', '')}",
                    "is_inline": body.get("is_inline", False),
                    "data_sources": [{"id": DS, "name": "Spend"}],
                }
            )
        if method == "get" and path == f"/databases/{DB}":
            return ok({"object": "database", "id": DB, "data_sources": [{"id": DS, "name": "Spend"}]})
        if method == "patch" and path == f"/databases/{DB}":
            return ok({"object": "database", "id": DB, **kwargs["json"]})
        if method == "get" and path == f"/data_sources/{DS}":
            return ok(SCHEMA)
        if method == "post" and path == "/views":
            body = kwargs["json"]
            vid = f"view-{len(self.views)}"
            parent_db = body.get("database_id") or "linked-db-block"
            view = {
                "object": "view",
                "id": vid,
                "parent": {"type": "database_id", "database_id": parent_db},
                "name": body["name"],
                "type": body["type"],
                "data_source_id": body.get("data_source_id"),
                "url": f"https://www.notion.so/{vid}",
                **{k: body[k] for k in ("filter", "sorts", "quick_filters", "configuration") if k in body},
            }
            self.views[vid] = view
            return ok(view)
        if method == "get" and path == "/views":
            return ok(
                {"object": "list", "results": [{"object": "view", "id": v} for v in self.views], "has_more": False}
            )
        if method == "get" and path.startswith("/views/"):
            return ok(self.views[path.split("/")[2]])
        if method == "patch" and path.startswith("/views/"):
            view = self.views[path.split("/")[2]]
            for key, value in kwargs["json"].items():
                if key == "configuration":
                    view.setdefault("configuration", {}).update(value)
                else:
                    view[key] = value
            return ok(view)
        if method == "delete" and path.startswith("/views/"):
            vid = path.split("/")[2]
            if len(self.views) == 1:
                return httpx.Response(
                    400, json={"code": "validation_error"}
                ), "Error: Notion API 400: a database must always have at least one view"
            view = self.views.pop(vid)
            return ok({"object": "view", "id": vid, "type": view["type"]})
        raise AssertionError(f"Unexpected request: {method} {url}")

    def bodies(self, method: str, suffix: str) -> list[dict]:
        return [c["json"] for c in self.calls if c["method"] == method and c["url"].endswith(suffix)]


def _handlers():
    executor = _SafeIntegrationExecutor()
    build_tools("fake-token", executor)
    return executor._handlers


@pytest.mark.asyncio
async def test_acceptance_inline_database_board_and_weekly_chart_then_read_back():
    fake = FakeNotion()
    h = _handlers()
    with patch("app.integrations.providers.notion._common.safe_request", new=fake):
        created = await h["create_notion_database"](
            parent_page_id=PAGE,
            title="Spend",
            properties_json='{"Name": {"title": {}}, "Team": {"select": {}}, "Amount": {"number": {}}, "Date": {"date": {}}}',
            is_inline=True,
        )
        board = await h["create_notion_view"](
            name="By team",
            type="board",
            database_id=DB,
            configuration_json={"group_by": {"type": "select", "property_id": "Team", "sort": {"type": "manual"}}},
        )
        chart = await h["create_notion_view"](
            name="Weekly spend",
            type="chart",
            database_id=DB,
            after_view_id="view-1",
            configuration_json=(
                '{"chart_type": "column", "x_axis": {"type": "date", "property_id": "Date", "group_by": "week",'
                ' "sort": {"type": "ascending"}}, "y_axis": {"aggregator": "sum", "property_id": "amount"}}'
            ),
        )
        listing = await h["list_notion_views"](database_id=DB)

    assert "Database created inline in its page" in created
    assert fake.bodies("post", "/databases")[0]["is_inline"] is True

    assert "View created on database" in board and "[board]" in board
    assert "[chart]" in chart
    board_body, chart_body = fake.bodies("post", "/views")
    assert board_body["data_source_id"] == DS  # resolved from the database id
    assert board_body["database_id"] == DB
    assert board_body["configuration"] == {
        "type": "board",
        "group_by": {"type": "select", "property_id": "Tm%3D", "sort": {"type": "manual"}},
    }
    # Names (case-insensitive) become property ids; the type is filled in.
    assert chart_body["configuration"]["type"] == "chart"
    assert chart_body["configuration"]["x_axis"]["property_id"] == "Dt%3F"
    assert chart_body["configuration"]["x_axis"]["group_by"] == "week"
    assert chart_body["configuration"]["y_axis"] == {"aggregator": "sum", "property_id": "Am%40"}
    assert chart_body["position"] == {"type": "after_view", "view_id": "view-1"}

    assert listing.startswith("3 view(s) of database")
    assert "Default view [table]" in listing
    assert "By team [board]" in listing and '"group_by"' in listing
    assert "Weekly spend [chart]" in listing and '"aggregator":"sum"' in listing


@pytest.mark.asyncio
async def test_linked_view_on_a_page_uses_create_database():
    fake = FakeNotion()
    h = _handlers()
    with patch("app.integrations.providers.notion._common.safe_request", new=fake):
        out = await h["create_notion_view"](
            name="Spend (linked)",
            type="table",
            page_id=PAGE,
            data_source_id=DB,
            after_block_id="block-heading",
            show_data_source_title=False,
        )
    body = fake.bodies("post", "/views")[0]
    assert body["create_database"] == {
        "parent": {"type": "page_id", "page_id": PAGE},
        "show_data_source_title": False,
        "position": {"type": "after_block", "block_id": "block-heading"},
    }
    assert "database_id" not in body and body["data_source_id"] == DS
    assert "(linked view)" in out and "Linked database block: linked-db-block" in out


@pytest.mark.asyncio
async def test_update_view_merges_configuration_and_clears_fields():
    fake = FakeNotion()
    fake.views["view-1"] = {
        "object": "view",
        "id": "view-1",
        "name": "By team",
        "type": "board",
        "data_source_id": DS,
        "filter": {"property": "Team", "select": {"equals": "R&D"}},
        "configuration": {"type": "board", "group_by": {"type": "select", "property_id": "Tm%3D"}},
    }
    h = _handlers()
    with patch("app.integrations.providers.notion._common.safe_request", new=fake):
        out = await h["update_notion_view"](
            view_id="view-1",
            name="Board",
            configuration_json='{"sub_group_by": {"type": "date", "property_id": "Date", "group_by": "month", "sort": {"type": "ascending"}}}',
            clear="filter",
        )
    body = fake.bodies("patch", "/views/view-1")[0]
    assert body["filter"] is None
    assert body["name"] == "Board"
    assert body["configuration"]["type"] == "board"
    assert body["configuration"]["sub_group_by"]["property_id"] == "Dt%3F"
    assert "updated (configuration, filter, name)" in out


@pytest.mark.asyncio
async def test_unknown_property_name_is_refused_before_any_write():
    fake = FakeNotion()
    h = _handlers()
    with patch("app.integrations.providers.notion._common.safe_request", new=fake):
        out = await h["create_notion_view"](
            name="x",
            type="board",
            database_id=DB,
            configuration_json={"group_by": {"type": "select", "property_id": "Owner", "sort": {"type": "manual"}}},
        )
    assert out.startswith("Error: unknown property 'Owner'")
    assert "Name, Team, Amount, Date" in out
    assert not fake.bodies("post", "/views")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"type": "pivot", "database_id": DB}, "type must be one of"),
        ({"type": "table"}, "exactly one target"),
        ({"type": "table", "database_id": DB, "page_id": PAGE}, "exactly one target"),
        (
            {"type": "table", "page_id": PAGE, "data_source_id": DS, "position": "start"},
            "only apply to a view created with database_id",
        ),
        ({"type": "table", "database_id": DB, "after_block_id": "b"}, "after_block_id only applies"),
        (
            {"type": "board", "database_id": DB, "configuration_json": '{"type": "table"}'},
            "does not match the view type",
        ),
        ({"type": "table", "page_id": PAGE}, "pass data_source_id"),
    ],
)
async def test_create_view_argument_errors_send_nothing(kwargs, message):
    fake = FakeNotion()
    h = _handlers()
    with patch("app.integrations.providers.notion._common.safe_request", new=fake):
        out = await h["create_notion_view"](name="x", **kwargs)
    assert out.startswith("Error:") and message in out
    assert not fake.bodies("post", "/views")


@pytest.mark.asyncio
async def test_delete_view_and_last_view_refusal():
    fake = FakeNotion()
    fake.views["view-1"] = {"object": "view", "id": "view-1", "name": "B", "type": "board"}
    h = _handlers()
    with patch("app.integrations.providers.notion._common.safe_request", new=fake):
        first = await h["delete_notion_view"](view_id="view-1")
        last = await h["delete_notion_view"](view_id="view-default")
    assert first == "View view-1 deleted."
    assert "at least one view" in last


@pytest.mark.asyncio
async def test_update_database_is_inline_goes_to_the_database_container():
    fake = FakeNotion()
    h = _handlers()
    with patch("app.integrations.providers.notion._common.safe_request", new=fake):
        out = await h["update_notion_database"](database_id=DB, is_inline=True)
    assert fake.bodies("patch", f"/databases/{DB}") == [{"is_inline": True}]
    assert "shown inline" in out


@pytest.mark.asyncio
async def test_get_view_returns_the_configuration_whole():
    fake = FakeNotion()
    fake.views["view-1"] = {
        "object": "view",
        "id": "view-1",
        "name": "Weekly",
        "type": "chart",
        "data_source_id": DS,
        "configuration": {"type": "chart", "chart_type": "line", "cumulative": True},
        "created_by": {"id": "u1"},
    }
    h = _handlers()
    with patch("app.integrations.providers.notion._common.safe_request", new=fake):
        out = await h["get_notion_view"](view_id="view-1")
    assert '"cumulative": true' in out
    assert "created_by" not in out
