"""Tests for the Planhat record tools beyond the first objects.

The Planhat tool list of the Product team asks for the tools of every object of
Planhat's REST API. Those tools are generated from one resource table, so each
test here pins one tool against the contract of Planhat's REST reference
(https://www.planhat.com/developers/api): the method, the path, the query
parameters or body it sends, and how its answer reads.

Every test mocks ``safe_request`` of the provider module.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.integrations.providers import planhat
from app.integrations.providers.planhat import build_tools

BASE = "https://api.planhat.com"
COMPANY = "61006bc89a3e0b702ed8ea49"


def _tools() -> tuple[dict[str, Any], dict[str, Any]]:
    executor = MagicMock()
    executor.register = MagicMock()
    definitions = {t.name: t for t in build_tools("fake-token", executor)}
    handlers = {c[0][0]: c[0][1] for c in executor.register.call_args_list}
    return handlers, definitions


HANDLERS, DEFINITIONS = _tools()


async def _call(tool: str, payload: Any = None, **kwargs: Any):
    """Run a tool against a mocked ``safe_request``; return (text, the call)."""
    with patch.object(planhat, "safe_request", new_callable=AsyncMock) as mock_req:
        mock_req.return_value = (httpx.Response(200, json=payload), None)
        text = await HANDLERS[tool](**kwargs)
    return text, mock_req


def _sent(mock_req: AsyncMock) -> tuple[str, str, dict[str, Any]]:
    """(method, url, keyword arguments) of the one request a tool made."""
    mock_req.assert_awaited_once()
    args = mock_req.call_args
    return args[0][1], args[0][2], args[1]


# One sample record per route, shaped like Planhat's documented answers.
SAMPLES: dict[str, dict[str, Any]] = {
    "deals": {
        "_id": "d1",
        "name": "Acme Renewal 2026",
        "companyName": "Acme",
        "companyId": COMPANY,
        "stage": "Negotiation",
        "mrr": 5000,
        "arr": 60000,
        "closeDate": "2026-09-30T00:00:00.000Z",
        "subscriptionsCount": 2,
    },
    "lineitems": {
        "_id": "li1",
        "productName": "Platform",
        "productType": "subscription",
        "status": "ongoing",
        "mrr": 900,
        "fromDate": "2026-01-01T00:00:00.000Z",
        "dealName": "Acme Renewal 2026",
        "dealId": "d1",
    },
    "products": {"_id": "p1", "name": "Platform", "type": "subscription", "mrr": 500, "currency": "EUR"},
    "invoices": {
        "_id": "inv1",
        "invoiceNo": 12,
        "status": "pending",
        "amountTotal": 10000,
        "currency": "USD",
        "invoiceDate": 18836,
        "dueDate": 19201,
        "cName": "Tenet",
        "lineItems": [{"product": "Advanced Onboarding", "amount": 10000, "dateFrom": 18836}],
    },
    "sales": {
        "_id": "s1",
        "product": "Onboarding",
        "value": 2500,
        "_currency": "USD",
        "salesDate": "2026-03-02T00:00:00.000Z",
        "companyName": "Acme",
    },
    "churn": {
        "_id": "ch1",
        "churnDate": "2021-07-28T00:00:00.000Z",
        "reasons": ["Change in leadership", "Budget cuts"],
        "value": 2000,
        "currency": "USD",
        "comment": "Could return",
        "companyName": "Acme",
    },
    "nps": {
        "_id": "n1",
        "score": 9,
        "scoreType": "promoter",
        "comment": "Great support",
        "email": "jane@test.com",
        "dateAnswered": "2021-07-29T20:09:50.914Z",
    },
    "assets": {"_id": "a1", "name": "Prod instance", "companyName": "Acme", "status": "active", "value": 1200},
    "issues": {
        "_id": "is1",
        "title": "Problem with integration",
        "status": "Open",
        "priority": "High",
        "companies": [{"id": COMPANY, "name": "Tenet"}],
        "endusers": [{"id": "e1", "name": "Lara Croft"}],
    },
    "projects": {"_id": "pr1", "name": "Onboarding", "companyName": "Acme", "startDate": "2026-02-01T00:00:00.000Z"},
    "objectives": {"_id": "o1", "name": "Adopt the API", "health": 3, "companyName": "Acme"},
    "campaigns": {"_id": "cp1", "name": "Q4 renewal push", "campaignPurpose": "Renewals", "companyName": "Acme"},
    "timeentries": {
        "_id": "te1",
        "date": "2025-01-30T00:00:00.000Z",
        "hours": 5,
        "description": "Worked on the integration issue",
        "timesheetStatus": "draft",
    },
    "timesheets": {
        "_id": "ts1",
        "status": "submitted",
        "dateFrom": 20156,
        "dateTo": 20163,
        "assignedId": "u1",
        "timeEntries": ["te1", "te2"],
    },
    "users": {
        "_id": "u1",
        "firstName": "Ada",
        "lastName": "Lovelace",
        "nickName": "ada",
        "email": "ada@example.com",
        "roles": ["csm"],
    },
    "customfields": {"_id": "cf1", "name": "PO Number", "parent": "invoice", "type": "text"},
    "licenses": {
        "_id": "l1",
        "product": "Large License",
        "companyName": "Tenet",
        "mrr": 83,
        "fromDate": "2021-07-27T00:00:00.000Z",
        "renewalStatus": "ongoing",
    },
    "opportunities": {
        "_id": "op1",
        "title": "Expansion",
        "salesStage": "Proposal",
        "status": "active",
        "companyName": "Acme",
        "mrr": 400,
    },
    "tasks": {
        "_id": "t1",
        "action": "Send invoice",
        "description": "Full description of the task",
        "status": "In-progress",
        "companyName": "Acme",
        "startTime": "2026-05-01T00:00:00.000Z",
    },
}

# ── list tools ────────────────────────────────────────────────────────────
# (tool, route, extra arguments, expected query parameters, text of the list)
LIST_CASES = [
    (
        "list_planhat_deals",
        "deals",
        {"company_id": COMPANY},
        {"companyId": COMPANY},
        "Acme Renewal 2026 | Stage: Negotiation",
    ),
    (
        "list_planhat_line_items",
        "lineitems",
        {"company_id": COMPANY, "deal_id": "d1"},
        {"companyId": COMPANY, "dealId": "d1"},
        "Product: Platform | Type: subscription",
    ),
    ("list_planhat_products", "products", {}, {}, "Platform | Type: subscription | MRR: $500"),
    (
        "list_planhat_invoices",
        "invoices",
        {"company_id": COMPANY},
        {"companyId": COMPANY},
        "Invoice: 12 | Status: pending | Total: 10,000.00",
    ),
    ("list_planhat_sales", "sales", {}, {}, "Onboarding | Value: 2,500.00"),
    (
        "list_planhat_churn",
        "churn",
        {"company_id": COMPANY},
        {"companyId": COMPANY},
        "Reasons: Change in leadership, Budget cuts",
    ),
    ("list_planhat_nps", "nps", {"expiry_days": 90}, {"npsExpiryDay": "90"}, "Score: 9 | Type: promoter"),
    (
        "list_planhat_issues",
        "issues",
        {"company_id": COMPANY},
        {"companyId": COMPANY},
        "Problem with integration | Status: Open | Priority: High | Companies: Tenet",
    ),
    ("list_planhat_projects", "projects", {}, {}, "Onboarding | Company: Acme | Start: 2026-02-01"),
    ("list_planhat_objectives", "objectives", {}, {}, "Adopt the API | Health: 3"),
    ("list_planhat_campaigns", "campaigns", {}, {}, "Q4 renewal push | Purpose: Renewals"),
    (
        "list_planhat_time_entries",
        "timeentries",
        {"company_id": COMPANY},
        {"companyId": COMPANY},
        "Date: 2025-01-30 | Hours: 5",
    ),
    ("list_planhat_timesheets", "timesheets", {}, {}, "Status: submitted | From: 2025-"),
    ("list_planhat_users", "users", {}, {}, "Ada Lovelace | Email: ada@example.com"),
    ("list_planhat_custom_fields", "customfields", {}, {}, "PO Number | Object: invoice | Type: text"),
]


@pytest.mark.parametrize(("tool", "route", "args", "params", "expected"), LIST_CASES)
@pytest.mark.asyncio
async def test_list_tool_reads_the_collection(tool, route, args, params, expected):
    text, mock_req = await _call(tool, [SAMPLES[route]], count=7, **args)

    method, url, kwargs = _sent(mock_req)
    assert (method, url) == ("get", f"{BASE}/{route}")
    assert kwargs["params"] == {"limit": "7", **params}
    assert expected in text
    assert f"ID: {SAMPLES[route]['_id']}" in text


@pytest.mark.parametrize("tool", [c[0] for c in LIST_CASES])
@pytest.mark.asyncio
async def test_list_tool_reports_an_empty_page_and_a_provider_error(tool):
    text, _ = await _call(tool, [])
    assert text.startswith("No ")

    with patch.object(planhat, "safe_request", new_callable=AsyncMock) as mock_req:
        mock_req.return_value = (None, "Error: Planhat rate limit")
        assert await HANDLERS[tool]() == "Error: Planhat rate limit"


@pytest.mark.asyncio
async def test_list_tool_clamps_the_count_and_drops_invented_arguments():
    _, mock_req = await _call("list_planhat_deals", [], count=999999, invented="x")
    assert _sent(mock_req)[2]["params"] == {"limit": "2000"}

    _, mock_req = await _call("list_planhat_users", [], count="not a number")
    assert _sent(mock_req)[2]["params"] == {"limit": "20"}


@pytest.mark.asyncio
async def test_list_custom_fields_filters_by_object_here():
    """The endpoint has no object filter: a wide page is read, then narrowed."""
    page = [
        {"_id": "cf1", "name": "PO Number", "parent": "invoice", "type": "text"},
        {"_id": "cf2", "name": "Tier", "parent": "company", "type": "list"},
        {"_id": "cf3", "name": "Region", "parent": "company", "type": "text"},
    ]
    text, mock_req = await _call("list_planhat_custom_fields", page, object="Company", count=1)

    assert _sent(mock_req)[2]["params"] == {"limit": "200"}
    assert "Tier" in text and "Region" not in text and "PO Number" not in text


@pytest.mark.asyncio
async def test_list_rejects_a_non_list_answer():
    text, _ = await _call("list_planhat_deals", {"unexpected": True})
    assert text.startswith("Error:")


# ── get tools ─────────────────────────────────────────────────────────────
# (tool, id argument, route, text of the detail)
GET_CASES = [
    ("get_planhat_task", "task_id", "tasks", "Title: Send invoice\nDescription: Full description of the task"),
    ("get_planhat_opportunity", "opportunity_id", "opportunities", "Sales Stage: Proposal"),
    ("get_planhat_license", "license_id", "licenses", "Renewal Status: ongoing"),
    ("get_planhat_deal", "deal_id", "deals", "Stage: Negotiation\nOwner ID: N/A\nMRR: $5,000"),
    ("get_planhat_line_item", "line_item_id", "lineitems", "Deal: Acme Renewal 2026"),
    ("get_planhat_product", "product_id", "products", "Name: Platform"),
    ("get_planhat_invoice", "invoice_id", "invoices", "Invoice lines:\n  - Advanced Onboarding | Amount: 10000"),
    ("get_planhat_sale", "sale_id", "sales", "Product: Onboarding"),
    ("get_planhat_churn", "churn_id", "churn", "Churn Date: 2021-07-28"),
    ("get_planhat_nps", "nps_id", "nps", "Score Type: promoter"),
    ("get_planhat_asset", "asset_id", "assets", "Name: Prod instance"),
    ("get_planhat_issue", "issue_id", "issues", "Endusers: Lara Croft"),
    ("get_planhat_project", "project_id", "projects", "Name: Onboarding"),
    ("get_planhat_objective", "objective_id", "objectives", "Health: 3"),
    ("get_planhat_campaign", "campaign_id", "campaigns", "Purpose: Renewals"),
    ("get_planhat_time_entry", "time_entry_id", "timeentries", "Description: Worked on the integration issue"),
    ("get_planhat_timesheet", "timesheet_id", "timesheets", "Entries: te1, te2"),
    ("get_planhat_user", "user_id", "users", "Name: Ada Lovelace"),
    ("get_planhat_custom_field", "custom_field_id", "customfields", "Object: invoice"),
]


@pytest.mark.parametrize(("tool", "id_arg", "route", "expected"), GET_CASES)
@pytest.mark.asyncio
async def test_get_tool_reads_one_record(tool, id_arg, route, expected):
    text, mock_req = await _call(tool, SAMPLES[route], **{id_arg: f"  {SAMPLES[route]['_id']}  "})

    method, url, _ = _sent(mock_req)
    assert (method, url) == ("get", f"{BASE}/{route}/{SAMPLES[route]['_id']}")
    assert expected in text
    assert text.endswith(f"ID: {SAMPLES[route]['_id']}")


@pytest.mark.parametrize(("tool", "id_arg", "route", "expected"), GET_CASES)
@pytest.mark.asyncio
async def test_get_tool_refuses_a_placeholder_id_without_a_request(tool, id_arg, route, expected):
    for bad in ("", "N/A", None, 42):
        with patch.object(planhat, "safe_request", new_callable=AsyncMock) as mock_req:
            text = await HANDLERS[tool](**{id_arg: bad})
        mock_req.assert_not_called()
        assert "ID is missing or invalid" in text


@pytest.mark.asyncio
async def test_get_tool_keeps_an_id_inside_one_path_segment():
    _, mock_req = await _call("get_planhat_deal", SAMPLES["deals"], deal_id="../companies/x")
    assert _sent(mock_req)[1] == f"{BASE}/deals/..%2Fcompanies%2Fx"


@pytest.mark.asyncio
async def test_get_deal_line_item_and_product_take_an_external_or_source_key():
    for tool, arg, route in (
        ("get_planhat_deal", "deal_id", "deals"),
        ("get_planhat_line_item", "line_item_id", "lineitems"),
        ("get_planhat_product", "product_id", "products"),
    ):
        _, mock_req = await _call(tool, SAMPLES[route], **{arg: "extid-ABC-1"})
        assert _sent(mock_req)[1] == f"{BASE}/{route}/extid-ABC-1"
        assert "extid-" in DEFINITIONS[tool].description


@pytest.mark.asyncio
async def test_get_tool_surfaces_the_provider_error_and_rejects_a_list_answer():
    with patch.object(planhat, "safe_request", new_callable=AsyncMock) as mock_req:
        mock_req.return_value = (None, "Error: Planhat resource not found while trying to get deal.")
        assert "not found" in await HANDLERS["get_planhat_deal"](deal_id="d1")

    text, _ = await _call("get_planhat_deal", [], deal_id="d1")
    assert text.startswith("Error:")


# ── create tools ──────────────────────────────────────────────────────────
# (tool, route, arguments, the body Planhat receives)
CREATE_CASES = [
    (
        "create_planhat_deal",
        "deals",
        {
            "company_id": COMPANY,
            "name": "Acme Renewal",
            "stage": "Negotiation",
            "mrr": 5000,
            "close_date": "2026-09-30",
            "external_id": "ext-1",
        },
        {
            "companyId": COMPANY,
            "name": "Acme Renewal",
            "stage": "Negotiation",
            "mrr": 5000,
            "closeDate": "2026-09-30",
            "externalId": "ext-1",
        },
    ),
    (
        "create_planhat_line_item",
        "lineitems",
        {
            "deal_id": "d1",
            "from_date": "2026-01-01",
            "to_date": "2026-12-31",
            "mrr": 900.5,
            "product_type": "subscription",
            "fixed_period": True,
        },
        {
            "dealId": "d1",
            "fromDate": "2026-01-01",
            "toDate": "2026-12-31",
            "mrr": 900.5,
            "productType": "subscription",
            "fixedPeriod": True,
        },
    ),
    (
        "create_planhat_product",
        "products",
        {"name": "Platform", "product_type": "fee", "value": 250, "currency": "EUR"},
        {"name": "Platform", "type": "fee", "value": 250, "currency": "EUR"},
    ),
    (
        "create_planhat_invoice",
        "invoices",
        {
            "company_id": COMPANY,
            "currency": "USD",
            "invoice_date": "2021-07-28",
            "due_date": "2022-07-28",
            "amount_total": 10000,
            "line_items_json": '[{"product": "Advanced Onboarding", "amount": 10000}]',
        },
        {
            "cId": COMPANY,
            "currency": "USD",
            "invoiceDate": 18836,
            "dueDate": 19201,
            "amountTotal": 10000,
            "lineItems": [{"product": "Advanced Onboarding", "amount": 10000}],
        },
    ),
    (
        "create_planhat_sale",
        "sales",
        {"company_id": COMPANY, "sales_date": "2026-03-02", "value": 2500, "currency": "USD", "product": "Onboarding"},
        {"companyId": COMPANY, "salesDate": "2026-03-02", "value": 2500, "_currency": "USD", "product": "Onboarding"},
    ),
    (
        "create_planhat_churn",
        "churn",
        {
            "company_id": COMPANY,
            "churn_date": "2021-07-28",
            "reasons": ["Budget cuts"],
            "value": 2000,
            "currency": "USD",
            "comment": "Could return",
        },
        {
            "companyId": COMPANY,
            "churnDate": "2021-07-28",
            "reasons": ["Budget cuts"],
            "value": 2000,
            "currency": "USD",
            "comment": "Could return",
        },
    ),
    (
        "create_planhat_nps",
        "nps",
        {"email": "jane@test.com", "score": 7, "comment": "Fine"},
        {"email": "jane@test.com", "score": 7, "comment": "Fine"},
    ),
    (
        "create_planhat_asset",
        "assets",
        {"company_id": COMPANY, "name": "Prod instance", "currency": "USD", "external_id": "inst-1"},
        {"companyId": COMPANY, "name": "Prod instance", "_currency": "USD", "externalId": "inst-1"},
    ),
    (
        "create_planhat_issue",
        "issues",
        {"title": "Problem with integration", "company_ids": [COMPANY], "enduser_ids": "e1, e2", "status": "Open"},
        {"title": "Problem with integration", "companyIds": [COMPANY], "enduserIds": ["e1", "e2"], "status": "Open"},
    ),
    (
        "create_planhat_project",
        "projects",
        {"company_id": COMPANY, "name": "Onboarding", "start_date": "2026-02-01", "end_date": "2026-04-01"},
        {"companyId": COMPANY, "name": "Onboarding", "startDate": "2026-02-01", "endDate": "2026-04-01"},
    ),
    (
        "create_planhat_objective",
        "objectives",
        {"company_id": COMPANY, "name": "Adopt the API", "health": 3},
        {"companyId": COMPANY, "name": "Adopt the API", "health": 3},
    ),
    (
        "create_planhat_campaign",
        "campaigns",
        {"company_id": COMPANY, "name": "Q4 renewal push", "campaign_purpose": "Renewals"},
        {"companyId": COMPANY, "name": "Q4 renewal push", "campaignPurpose": "Renewals"},
    ),
    (
        "create_planhat_time_entry",
        "timeentries",
        {"date": "2025-01-30", "hours": 5, "description": "Worked on it", "is_billable": False},
        {"date": "2025-01-30", "hours": 5, "description": "Worked on it", "isBillable": False},
    ),
    (
        "create_planhat_timesheet",
        "timesheets",
        {
            "assigned_id": "u1",
            "assigned_model": "User",
            "date_from": "2025-03-09",
            "date_to": "2025-03-16",
            "time_entry_ids": ["te1", "te2"],
        },
        {
            "assignedId": "u1",
            "assignedModel": "User",
            "dateFrom": 20156,
            "dateTo": 20163,
            "timeEntries": [{"_id": "te1"}, {"_id": "te2"}],
        },
    ),
    (
        "create_planhat_user",
        "users",
        {"first_name": "Ada", "last_name": "Lovelace", "nickname": "ada", "email": "ada@example.com", "roles": ["csm"]},
        {"firstName": "Ada", "lastName": "Lovelace", "nickName": "ada", "email": "ada@example.com", "roles": ["csm"]},
    ),
    (
        "create_planhat_custom_field",
        "customfields",
        {"name": "Tier", "object": "company", "type": "list", "list_values": ["Gold", "Silver"], "is_hidden": False},
        {"name": "Tier", "parent": "company", "type": "list", "listValues": ["Gold", "Silver"], "isHidden": False},
    ),
    (
        "create_planhat_license",
        "licenses",
        {
            "company_id": COMPANY,
            "from_date": "2021-07-27",
            "to_date": "2022-07-27",
            "product": "Large License",
            "mrr": 83.5,
            "currency": "USD",
            "fixed_period": True,
            "renewal_period": 12,
        },
        {
            "companyId": COMPANY,
            "fromDate": "2021-07-27",
            "toDate": "2022-07-27",
            "product": "Large License",
            "mrr": 83.5,
            "_currency": "USD",
            "fixedPeriod": True,
            "renewalPeriod": 12,
        },
    ),
]


@pytest.mark.parametrize(("tool", "route", "args", "body"), CREATE_CASES)
@pytest.mark.asyncio
async def test_create_tool_posts_the_documented_body(tool, route, args, body):
    text, mock_req = await _call(tool, {"_id": "new1"}, **args)

    method, url, kwargs = _sent(mock_req)
    assert (method, url) == ("post", f"{BASE}/{route}")
    assert kwargs["json"] == body
    assert text.endswith("created. ID: new1")


@pytest.mark.parametrize(("tool", "route", "args", "body"), CREATE_CASES)
@pytest.mark.asyncio
async def test_create_tool_names_the_missing_required_argument(tool, route, args, body):
    required = DEFINITIONS[tool].input_schema["required"]
    for name in required:
        partial = {k: v for k, v in args.items() if k != name}
        with patch.object(planhat, "safe_request", new_callable=AsyncMock) as mock_req:
            text = await HANDLERS[tool](**partial)
        mock_req.assert_not_called()
        assert text.startswith("Error:") and name in text


@pytest.mark.asyncio
async def test_create_tool_sends_custom_fields_and_ignores_invented_arguments():
    _, mock_req = await _call(
        "create_planhat_sale",
        {"_id": "s9"},
        company_id=COMPANY,
        sales_date="2026-03-02",
        value="2500",
        currency="USD",
        custom_json='{"Contract type": "Annual"}',
        invented="x",
    )
    body = _sent(mock_req)[2]["json"]
    assert body["custom"] == {"Contract type": "Annual"}
    assert body["value"] == 2500 and "invented" not in body


@pytest.mark.parametrize(
    ("tool", "args", "message"),
    [
        (
            "create_planhat_sale",
            {"company_id": COMPANY, "sales_date": "2026-03-02", "value": "lots", "currency": "USD"},
            "value must be a number",
        ),
        (
            "create_planhat_invoice",
            {"company_id": COMPANY, "invoice_date": "last friday"},
            "invoice_date must be an ISO date",
        ),
        (
            "create_planhat_invoice",
            {"company_id": COMPANY, "line_items_json": "{}"},
            "line_items_json must be a JSON array",
        ),
        (
            "create_planhat_invoice",
            {"company_id": COMPANY, "line_items_json": "[oops"},
            "line_items_json must be valid JSON",
        ),
        (
            "create_planhat_sale",
            {"company_id": COMPANY, "sales_date": "2026-03-02", "value": 1, "currency": "USD", "custom_json": "[1]"},
            "custom_json must be a JSON object",
        ),
        (
            "create_planhat_line_item",
            {"deal_id": "d1", "from_date": "2026-01-01", "product_type": "gift"},
            "product_type must be one of subscription, fee",
        ),
        (
            "create_planhat_time_entry",
            {"date": "2025-01-30", "hours": 2, "is_billable": "maybe"},
            "is_billable must be true or false",
        ),
        ("create_planhat_asset", {"company_id": "N/A", "name": "x"}, "company ID is missing or invalid"),
    ],
)
@pytest.mark.asyncio
async def test_create_tool_rejects_a_bad_argument_without_a_request(tool, args, message):
    with patch.object(planhat, "safe_request", new_callable=AsyncMock) as mock_req:
        text = await HANDLERS[tool](**args)
    mock_req.assert_not_called()
    assert message in text


@pytest.mark.asyncio
async def test_create_deal_needs_a_name_or_a_key_besides_its_company():
    with patch.object(planhat, "safe_request", new_callable=AsyncMock) as mock_req:
        text = await HANDLERS["create_planhat_deal"](company_id=COMPANY, stage="Negotiation")
    mock_req.assert_not_called()
    assert "needs a name, an external_id or a source_id" in text

    _, mock_req = await _call("create_planhat_deal", {"_id": "d2"}, company_id=COMPANY, source_id="hs-9")
    assert _sent(mock_req)[2]["json"] == {"companyId": COMPANY, "sourceId": "hs-9"}


@pytest.mark.asyncio
async def test_create_tool_surfaces_the_provider_error():
    with patch.object(planhat, "safe_request", new_callable=AsyncMock) as mock_req:
        mock_req.return_value = (None, "Error: Planhat rejected the request (400)")
        text = await HANDLERS["create_planhat_product"](name="Platform")
    assert text == "Error: Planhat rejected the request (400)"


# ── update tools ──────────────────────────────────────────────────────────
UPDATE_CASES = [
    ("update_planhat_conversation", "conversation_id", "conversations"),
    ("update_planhat_license", "license_id", "licenses"),
    ("update_planhat_deal", "deal_id", "deals"),
    ("update_planhat_line_item", "line_item_id", "lineitems"),
    ("update_planhat_product", "product_id", "products"),
    ("update_planhat_invoice", "invoice_id", "invoices"),
    ("update_planhat_sale", "sale_id", "sales"),
    ("update_planhat_churn", "churn_id", "churn"),
    ("update_planhat_nps", "nps_id", "nps"),
    ("update_planhat_asset", "asset_id", "assets"),
    ("update_planhat_issue", "issue_id", "issues"),
    ("update_planhat_project", "project_id", "projects"),
    ("update_planhat_objective", "objective_id", "objectives"),
    ("update_planhat_campaign", "campaign_id", "campaigns"),
    ("update_planhat_time_entry", "time_entry_id", "timeentries"),
    ("update_planhat_timesheet", "timesheet_id", "timesheets"),
    ("update_planhat_user", "user_id", "users"),
    ("update_planhat_custom_field", "custom_field_id", "customfields"),
]


@pytest.mark.parametrize(("tool", "id_arg", "route"), UPDATE_CASES)
@pytest.mark.asyncio
async def test_update_tool_puts_the_json_object(tool, id_arg, route):
    text, mock_req = await _call(
        tool, {"_id": "r1"}, **{id_arg: " r1 ", "data_json": '{"status": "x", "custom": {"A": 1}}'}
    )

    method, url, kwargs = _sent(mock_req)
    assert (method, url) == ("put", f"{BASE}/{route}/r1")
    assert kwargs["json"] == {"status": "x", "custom": {"A": 1}}
    assert text.endswith(" r1 updated.")


@pytest.mark.parametrize(("tool", "id_arg", "route"), UPDATE_CASES)
@pytest.mark.asyncio
async def test_update_tool_refuses_a_bad_id_or_body_without_a_request(tool, id_arg, route):
    with patch.object(planhat, "safe_request", new_callable=AsyncMock) as mock_req:
        assert "ID is missing or invalid" in await HANDLERS[tool](**{id_arg: "none", "data_json": "{}"})
        assert "valid JSON" in await HANDLERS[tool](**{id_arg: "r1", "data_json": "{oops"})
        assert "JSON object" in await HANDLERS[tool](**{id_arg: "r1", "data_json": "[1]"})
    mock_req.assert_not_called()


# ── tools outside the table ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_companies_lean_filters_and_prints_the_keys():
    page = [{"_id": "c1", "name": "Acme", "externalId": "ext-1", "sourceId": "hs-1"}]
    text, mock_req = await _call(
        "list_planhat_companies_lean", page, status="customer", external_id="ext-1", source_id="hs-1", count=50
    )

    method, url, kwargs = _sent(mock_req)
    assert (method, url) == ("get", f"{BASE}/leancompanies")
    assert kwargs["params"] == {"limit": "50", "status": "customer", "externalId": "ext-1", "sourceId": "hs-1"}
    assert "Acme | External ID: ext-1 | Source ID: hs-1 | ID: c1" in text


@pytest.mark.asyncio
async def test_get_metrics_converts_dates_to_epoch_days():
    rows = [
        {"_id": "m1", "dimensionId": "logins", "time": "2021-08-20T00:00:00.000Z", "value": 5, "companyName": "Tenet"}
    ]
    text, mock_req = await _call(
        "get_planhat_metrics",
        rows,
        company_id=COMPANY,
        metric_id="logins",
        from_date="2021-08-01",
        to_date="2021-08-31",
        count=3,
    )

    method, url, kwargs = _sent(mock_req)
    assert (method, url) == ("get", f"{BASE}/dimensiondata")
    assert kwargs["params"] == {
        "cId": COMPANY,
        "limit": "3",
        "dimid": "logins",
        "from": "18840",
        "to": "18870",
    }
    assert "2021-08-20 | Metric: logins | Value: 5 | Company: Tenet" in text


@pytest.mark.asyncio
async def test_get_metrics_needs_a_company_and_valid_dates():
    with patch.object(planhat, "safe_request", new_callable=AsyncMock) as mock_req:
        assert "company ID is missing or invalid" in await HANDLERS["get_planhat_metrics"](company_id="")
        assert "from_date must be an ISO date" in await HANDLERS["get_planhat_metrics"](
            company_id=COMPANY, from_date="soon"
        )
    mock_req.assert_not_called()


@pytest.mark.asyncio
async def test_create_ticket_goes_through_the_ticket_bulk_upsert():
    result = {"created": 1, "updated": 0, "nonupdates": 0, "upsertedIds": ["t1"], "createdErrors": []}
    text, mock_req = await _call(
        "create_planhat_ticket",
        result,
        company_id=COMPANY,
        email="jane@test.com",
        title="Cannot log in",
        description="Since Monday",
        status="open",
        source_id="zd-119",
    )

    method, url, kwargs = _sent(mock_req)
    assert (method, url) == ("put", f"{BASE}/tickets")
    assert kwargs["json"] == [
        {
            "companyId": COMPANY,
            "email": "jane@test.com",
            "title": "Cannot log in",
            "source": "XTM One",
            "sourceId": "zd-119",
            "description": "Since Monday",
            "status": "open",
        }
    ]
    assert "created for company" in text and "IDs: t1" in text


@pytest.mark.asyncio
async def test_create_ticket_generates_a_distinct_source_id_each_time():
    result = {"created": 1, "upsertedIds": ["t1"]}
    ids = set()
    for _ in range(2):
        _, mock_req = await _call("create_planhat_ticket", result, company_id=COMPANY, email="a@b.co", title="T")
        ids.add(_sent(mock_req)[2]["json"][0]["sourceId"])
    assert len(ids) == 2 and all(i.startswith("xtm-one-") for i in ids)


@pytest.mark.asyncio
async def test_create_ticket_needs_an_email_and_reports_what_planhat_refused():
    with patch.object(planhat, "safe_request", new_callable=AsyncMock) as mock_req:
        text = await HANDLERS["create_planhat_ticket"](company_id=COMPANY, email=" ", title="T")
    mock_req.assert_not_called()
    assert "email is required" in text

    text, _ = await _call(
        "create_planhat_ticket",
        {"created": 0, "createdErrors": [{"error": "no match"}]},
        company_id=COMPANY,
        email="a@b.co",
        title="T",
    )
    assert text.startswith("Error:") and "no match" in text

    text, _ = await _call(
        "create_planhat_ticket", {"created": 0, "updated": 0}, company_id=COMPANY, email="a@b.co", title="T"
    )
    assert text.startswith("Error: Planhat did not create the ticket")


@pytest.mark.asyncio
async def test_update_ticket_matches_on_the_id_in_the_bulk_upsert():
    text, mock_req = await _call(
        "update_planhat_ticket", {"updated": 1}, ticket_id="60d4e139e9c01e379effa355", data_json='{"status": "Closed"}'
    )

    method, url, kwargs = _sent(mock_req)
    assert (method, url) == ("put", f"{BASE}/tickets")
    assert kwargs["json"] == [{"status": "Closed", "_id": "60d4e139e9c01e379effa355"}]
    assert text == "Ticket 60d4e139e9c01e379effa355 updated."


@pytest.mark.asyncio
async def test_update_ticket_says_when_nothing_matched():
    text, _ = await _call(
        "update_planhat_ticket", {"updated": 0, "nonupdates": 1}, ticket_id="t1", data_json='{"status": "Closed"}'
    )
    assert text.startswith("Ticket t1 was not changed")


@pytest.mark.asyncio
async def test_bulk_upsert_puts_the_array_on_the_collection():
    records = '[{"externalId": "ext-1", "stage": "Negotiation"}, {"sourceId": "hs-2", "stage": "Closed Won"}]'
    result = {"created": 1, "updated": 1, "nonupdates": 0, "upsertedIds": ["d9"]}
    text, mock_req = await _call("bulk_upsert_planhat_records", result, model="line_item", records_json=records)

    method, url, kwargs = _sent(mock_req)
    assert (method, url) == ("put", f"{BASE}/lineitems")
    assert kwargs["json"] == [
        {"externalId": "ext-1", "stage": "Negotiation"},
        {"sourceId": "hs-2", "stage": "Closed Won"},
    ]
    assert text == "Created: 1 | Updated: 1 | Unchanged: 0 | IDs: d9"


@pytest.mark.asyncio
async def test_bulk_upsert_reports_the_errors_planhat_returns():
    text, _ = await _call(
        "bulk_upsert_planhat_records",
        {"created": 0, "updated": 1, "createdErrors": [{"msg": "companyId missing"}], "permissionErrors": []},
        model="deal",
        records_json='[{"name": "x"}]',
    )
    assert text.startswith("Error: Planhat refused part of the deal upsert")
    assert "companyId missing" in text and "Updated: 1" in text


@pytest.mark.parametrize(
    ("model", "records", "message"),
    [
        ("user", "[{}]", "model must be one of"),
        ("../admin", "[{}]", "model must be one of"),
        ("deal", "{}", "must be a JSON array"),
        ("deal", "[]", "non-empty JSON array of objects"),
        ("deal", "[1]", "non-empty JSON array of objects"),
        ("deal", "not json", "valid JSON"),
        ("deal", "[" + ",".join(["{}"] * 5001) + "]", "at most 5000 records"),
    ],
)
@pytest.mark.asyncio
async def test_bulk_upsert_refuses_a_bad_call_without_a_request(model, records, message):
    with patch.object(planhat, "safe_request", new_callable=AsyncMock) as mock_req:
        text = await HANDLERS["bulk_upsert_planhat_records"](model=model, records_json=records)
    mock_req.assert_not_called()
    assert message in text


@pytest.mark.asyncio
async def test_delete_record_deletes_one_record_by_model_and_id():
    text, mock_req = await _call("delete_planhat_record", {"ok": 1}, model="time_entry", record_id="te1")

    method, url, _ = _sent(mock_req)
    assert (method, url) == ("delete", f"{BASE}/timeentries/te1")
    assert text == "Time entry te1 deleted."

    _, mock_req = await _call("delete_planhat_record", {}, model="custom_field", record_id="cf1")
    assert _sent(mock_req)[1] == f"{BASE}/customfields/cf1"


@pytest.mark.parametrize(
    ("model", "record_id", "message"),
    [
        ("user", "u1", "model must be one of"),
        ("companies/../users", "x", "model must be one of"),
        ("deal", "N/A", "ID is missing or invalid"),
        ("deal", "", "ID is missing or invalid"),
    ],
)
@pytest.mark.asyncio
async def test_delete_record_refuses_an_unknown_model_or_a_placeholder_id(model, record_id, message):
    with patch.object(planhat, "safe_request", new_callable=AsyncMock) as mock_req:
        text = await HANDLERS["delete_planhat_record"](model=model, record_id=record_id)
    mock_req.assert_not_called()
    assert message in text


@pytest.mark.asyncio
async def test_delete_record_keeps_the_id_in_one_path_segment():
    _, mock_req = await _call("delete_planhat_record", {}, model="deal", record_id="../users/u1")
    assert _sent(mock_req)[1] == f"{BASE}/deals/..%2Fusers%2Fu1"


# ── registration ──────────────────────────────────────────────────────────


def test_every_definition_is_registered_and_names_are_unique():
    assert set(HANDLERS) == set(DEFINITIONS)
    executor = MagicMock()
    names = [t.name for t in build_tools("fake-token", executor)]
    assert len(names) == len(set(names))


def test_every_required_argument_is_declared_and_every_tool_is_planhat():
    for name, definition in DEFINITIONS.items():
        schema = definition.input_schema
        assert set(schema.get("required", [])) <= set(schema["properties"]), name
        assert definition.source == "integration:planhat", name
        assert definition.description.strip(), name


def test_the_new_tools_are_extended_so_a_tool_cap_drops_them_first():
    """The first 23 tools keep their priority; the extended ones go first."""
    core = {
        "get_planhat_task",
        "get_planhat_opportunity",
        "get_planhat_license",
        "get_planhat_asset",
    }
    for name in ("list_planhat_deals", "create_planhat_deal", "bulk_upsert_planhat_records", "delete_planhat_record"):
        assert DEFINITIONS[name].priority == 2
    for name in core:
        assert DEFINITIONS[name].priority == 1


def test_the_tools_the_rest_api_cannot_serve_are_not_registered():
    """Metrics and user activities are pushed with the workspace token in the URL
    of analytics.planhat.com, and search, field metadata and Pages exist only in
    Planhat's MCP server: no tool is offered for them."""
    for name in (
        "push_planhat_metrics",
        "track_planhat_user_activity",
        "bulk_track_planhat_user_activities",
        "search_planhat_records",
        "get_planhat_model_fields",
        "search_planhat_pages",
        "get_planhat_page",
        "create_planhat_page",
    ):
        assert name not in DEFINITIONS
