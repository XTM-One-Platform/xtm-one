# SPDX-License-Identifier: Apache-2.0

"""Planhat integration — Customer Success platform.

API docs: https://www.planhat.com/developers/api/introduction
Auth: Bearer token, either an OAuth Client access token (App Center > OAuth
  Client; each person's own account, scoped to their Planhat role) or a
  Private App API Access Token (user-agnostic). Both reach the same endpoints.
Base URL: https://api.planhat.com

Planhat field reference (commonly confused):
  Company: _id, name, h (health 0-100), phase, status, mrr, arr, mr (MRR+NRR30),
           customerFrom, customerTo (renewal date), csmScore (1-5), owner (objectId),
           tags, custom, description, country, web
  Enduser:  _id, email, firstName, lastName, name (auto), companyId, position,
            phone, nps, tags, featured, primary, custom
  Conversation: _id, companyId, subject, description, snippet, type, date, starred,
                pinned, sentiment, category, custom
  Task:     _id, companyId, mainType ("task"), action (title), description,
            startTime, endTime, status, isArchived, ownerId, custom
  Opportunity: _id, companyId, title, salesStage, status (active/won/lost),
               mrr, arr, nrr, dealDate, closeDate, ownerId, custom
  License:  _id, companyId, product, mrr, arr, value, _currency, fromDate, toDate,
            renewalStatus, renewalDate, renewalDaysFromNow, fixedPeriod, custom
  Asset:    _id, companyId, name, externalId, value, status, custom
  Ticket:   _id, companyId, subject, snippet, status, source, severity, email, custom
            (stored as Conversations of type "ticket" — the /tickets endpoint
             only lists/deletes, so a single ticket is fetched via /conversations/{id})
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any
from urllib.parse import quote
from uuid import uuid4

from app.core.egress import egress_client
from app.integrations.http import format_entity_list, safe_request
from app.tools.base import CallableToolExecutor, ToolDefinition, ToolResult, workspace_ingest_requested
from app.tools.effects import Effects

_PROVIDER = "Planhat"
_BASE_URL = "https://api.planhat.com"

# Placeholder values LLM agents pass when they never resolved a real _id.
# Sending them to Planhat wastes a round-trip on a guaranteed 400/404
# (a 600s assignment budget burned on failing lookups).
_INVALID_ID_PLACEHOLDERS = frozenset({"n/a", "na", "none", "null", "unknown", "undefined", "-"})


def _validate_planhat_id(raw_id: Any, entity: str, lookup_hint: str, tool: str) -> tuple[str, str | None]:
    """Normalize an agent-supplied Planhat ``_id`` and fail fast on placeholders.

    Returns ``(normalized_id, None)`` when the ID is usable, or
    ``("", error_message)`` when it is missing/whitespace/a placeholder/not a
    string, so the tool can return an actionable error without spending an
    HTTP call. Tool-call arguments come straight from provider JSON without
    type coercion, so non-string values (numbers, null, objects) must be
    treated as invalid rather than crashing on ``.strip()``.
    """
    normalized = raw_id.strip() if isinstance(raw_id, str) else ""
    if not normalized or normalized.lower() in _INVALID_ID_PLACEHOLDERS:
        return "", (
            f"Error: Planhat {entity} ID is missing or invalid. "
            f"Use {lookup_hint} to find a valid {entity} _id "
            f"before calling {tool}."
        )
    return normalized, None


# ── Formatting helpers ────────────────────────────────────────────────────


#: The fields a line of the company list shows, kept as its data.
_COMPANY_LINE_FIELDS = ("_id", "name", "h", "csmScore", "mrr", "phase", "status")


def _fmt_company(c: dict) -> str:
    health = c.get("h", "?")
    mrr = c.get("mrr", 0) or 0
    phase = c.get("phase", "?")
    status = c.get("status", "?")
    csm = c.get("csmScore", "?")
    return (
        f"{c.get('name', 'Unnamed')} | Health: {health} | CSM Score: {csm} "
        f"| MRR: ${mrr:,.0f} | Phase: {phase} | Status: {status} "
        f"| ID: {c.get('_id', '')}"
    )


def _fmt_company_detail(c: dict) -> str:
    mrr = c.get("mrr", 0) or 0
    arr = c.get("arr", 0) or 0
    return (
        f"Name: {c.get('name', '')}\n"
        f"Status: {c.get('status', '?')}\n"
        f"Phase: {c.get('phase', '?')}\n"
        f"Health: {c.get('h', '?')}\n"
        f"CSM Score: {c.get('csmScore', '?')}\n"
        f"MRR: ${mrr:,.0f}\n"
        f"ARR: ${arr:,.0f}\n"
        f"Customer From: {c.get('customerFrom', 'N/A')}\n"
        f"Renewal Date: {c.get('customerTo', 'N/A')}\n"
        f"Renewal Days: {c.get('renewalDaysFromNow', 'N/A')}\n"
        f"Owner ID: {c.get('owner', 'Unassigned')}\n"
        f"Country: {c.get('country', '')}\n"
        f"Website: {c.get('web', '')}\n"
        f"Tags: {', '.join(c.get('tags', []))}\n"
        f"Description: {c.get('description', '')}\n"
        f"Custom: {c.get('custom', {})}\n"
        f"ID: {c.get('_id', '')}"
    )


def _fmt_enduser(u: dict) -> str:
    return (
        f"{u.get('name', '')} | Email: {u.get('email', '')} "
        f"| Position: {u.get('position', '?')} | NPS: {u.get('nps', '?')} "
        f"| Company: {u.get('companyName', '?')} | ID: {u.get('_id', '')}"
    )


def _fmt_enduser_detail(u: dict) -> str:
    return (
        f"Name: {u.get('name', '')}\n"
        f"Email: {u.get('email', '')}\n"
        f"First Name: {u.get('firstName', '')}\n"
        f"Last Name: {u.get('lastName', '')}\n"
        f"Position: {u.get('position', '')}\n"
        f"Phone: {u.get('phone', '')}\n"
        f"Company: {u.get('companyName', '')} ({u.get('companyId', '')})\n"
        f"NPS: {u.get('nps', '?')}\n"
        f"NPS Comment: {u.get('npsComment', '')}\n"
        f"Featured: {u.get('featured', False)}\n"
        f"Tags: {', '.join(u.get('tags', []))}\n"
        f"Last Touch: {u.get('lastTouch', 'N/A')}\n"
        f"Custom: {u.get('custom', {})}\n"
        f"ID: {u.get('_id', '')}"
    )


def _fmt_when(raw: Any) -> str:
    """Render a Planhat ISO timestamp as ``YYYY-MM-DD HH:MM UTC``.

    Planhat stores dates as UTC ISO strings (``2026-11-04T06:44:57.000Z``);
    a value without a time part keeps its day-level form.
    """
    if not isinstance(raw, str) or not raw:
        return ""
    if len(raw) >= 16 and raw[10] == "T":
        return f"{raw[:10]} {raw[11:16]} UTC"
    return raw[:10]


# Ticket statuses that count as closed for the ``open`` / ``closed`` filter of
# list_planhat_tickets. Planhat ticket statuses are free text synced from the
# help desk (Queued, In Progress, Waiting for customer, Closed...).
_CLOSED_TICKET_STATUSES = frozenset({"closed", "solved", "resolved"})


def _ticket_severity(t: dict) -> Any:
    """Severity of a ticket: ``custom.Severity`` first, the raw field second.

    Help-desk syncs write the severity as a custom field; the top-level
    ``severity`` is usually empty, which made every list line read ``?``.
    """
    custom = t.get("custom")
    if isinstance(custom, dict):
        for key, value in custom.items():
            if key.lower() == "severity" and value not in (None, ""):
                return value
    raw = t.get("severity")
    return raw if raw not in (None, "") else "?"


def _ticket_matches_status(t: dict, wanted: str) -> bool:
    """``open`` = not closed, ``closed`` = closed, else a case-insensitive match."""
    status = str(t.get("status") or "").strip().lower()
    if wanted == "open":
        return status not in _CLOSED_TICKET_STATUSES
    if wanted == "closed":
        return status in _CLOSED_TICKET_STATUSES
    return status == wanted


def _fmt_conversation(c: dict) -> str:
    date = _fmt_when(c.get("date"))
    subj = c.get("subject", "")
    snippet = (c.get("snippet") or c.get("description") or "")[:200]
    sentiment = c.get("sentiment", "")
    sent_tag = f" [{sentiment}]" if sentiment else ""
    return (
        f"[{c.get('type', '?')}] {date} — {subj}{': ' + snippet if snippet else ''}{sent_tag} | ID: {c.get('_id', '')}"
    )


def _fmt_task(t: dict) -> str:
    done = "done" if t.get("isArchived") else "open"
    action = t.get("action", "") or t.get("description", "")
    start = (t.get("startTime") or "N/A")[:10]
    return (
        f"[{done}] {action} | Status: {t.get('status', '?')} "
        f"| Due: {start} | Company: {t.get('companyName', '?')} "
        f"| ID: {t.get('_id', '')}"
    )


def _fmt_opportunity(o: dict) -> str:
    mrr = o.get("mrr", 0) or 0
    arr = o.get("arr", 0) or 0
    return (
        f"{o.get('title', 'Untitled')} | Stage: {o.get('salesStage', '?')} "
        f"| Status: {o.get('status', '?')} | MRR: ${mrr:,.0f} | ARR: ${arr:,.0f} "
        f"| Company: {o.get('companyName', '?')} | ID: {o.get('_id', '')}"
    )


def _fmt_license(lic: dict) -> str:
    mrr = lic.get("mrr", 0) or 0
    return (
        f"{lic.get('product', 'N/A')} | MRR: ${mrr:,.0f} "
        f"| From: {(lic.get('fromDate') or 'N/A')[:10]} "
        f"| To: {(lic.get('toDate') or 'open')[:10]} "
        f"| Renewal: {lic.get('renewalStatus', '?')} "
        f"| Days to Renewal: {lic.get('renewalDaysFromNow', '?')} "
        f"| Company: {lic.get('companyName', '?')} | ID: {lic.get('_id', '')}"
    )


def _fmt_asset(a: dict) -> str:
    val = a.get("value", 0) or 0
    return (
        f"{a.get('name', 'Unnamed')} | Status: {a.get('status', '?')} "
        f"| Value: ${val:,.0f} "
        f"| Company: {a.get('companyName', '?')} | ID: {a.get('_id', '')}"
    )


def _fmt_ticket(t: dict) -> str:
    return (
        f"[{t.get('status', '?')}] {t.get('subject', t.get('title', ''))} "
        f"| Source: {t.get('source', '?')} | Severity: {_ticket_severity(t)} "
        f"| Company: {t.get('companyName', '?')} | ID: {t.get('_id', '')}"
    )


def _fmt_ticket_detail(t: dict) -> str:
    body = t.get("snippet") or t.get("description") or ""
    created = t.get("createDate") or t.get("date") or "N/A"
    return (
        f"Subject: {t.get('subject', t.get('title', ''))}\n"
        f"Status: {t.get('status', '?')}\n"
        f"Open: {t.get('isOpen', '?')}\n"
        f"Source: {t.get('source', '?')}\n"
        f"Severity: {_ticket_severity(t)}\n"
        f"Type: {t.get('type', '?')}\n"
        f"Email: {t.get('email', '')}\n"
        f"Company: {t.get('companyName', '')} ({t.get('companyId', '')})\n"
        f"Created: {created}\n"
        f"Updated: {t.get('updatedAt') or 'N/A'}\n"
        f"Tags: {', '.join(t.get('tags', []))}\n"
        f"Content: {body}\n"
        f"Custom: {t.get('custom', {})}\n"
        f"ID: {t.get('_id', '')}"
    )


def _fmt_conversation_detail(c: dict) -> str:
    body = c.get("description") or c.get("snippet") or ""
    users = c.get("users") or []
    names = [
        str(u.get("name") or u.get("email") or u.get("id") or "") if isinstance(u, dict) else str(u) for u in users
    ]
    return (
        f"Subject: {c.get('subject', '')}\n"
        f"Type: {c.get('type', '?')}\n"
        f"Date: {_fmt_when(c.get('date')) or 'N/A'}\n"
        f"Company: {c.get('companyName', '')} ({c.get('companyId', '')})\n"
        f"Users: {', '.join(n for n in names if n)}\n"
        f"Sentiment: {c.get('sentiment', '')}\n"
        f"Content: {body}\n"
        f"ID: {c.get('_id', '')}"
    )


# ── Record tools of the other Planhat objects ─────────────────────────────
#
# Every Planhat object shares one REST contract: ``GET /<route>`` lists
# (``limit``, ``offset``, ``sort``, ``select``, ``companyId``),
# ``GET|PUT|DELETE /<route>/{id}`` read, update and delete one record,
# ``POST /<route>`` creates one and ``PUT /<route>`` is the bulk upsert. The
# tools of the objects beyond the first ones are generated from the
# ``_Resource`` table below, so an object differs from another only by its route,
# its fields and what a line of its list shows.

#: The most companies one ``/companies`` call returns.
_COMPANIES_PER_CALL = 2000
_PH_COMPANY_HINT = "list_planhat_companies or search_planhat_companies"

# Planhat counts the dates of an invoice or a timesheet in days since 1970-01-01.
_EPOCH = date(1970, 1, 1)

# (label, key, kind). An empty label prints the bare value; a key joined with
# ``+`` prints its parts separated by a space. Kinds: ``t`` text, ``$`` whole
# currency amount, ``m`` amount with cents, ``d`` ISO date, ``e`` epoch day,
# ``l`` list, ``r`` list of {id, name} references, ``c`` count of a list.
_Show = tuple[str, str, str]


def _render(value: Any, kind: str) -> str | None:
    """Render one field of a record, or ``None`` when it holds nothing."""
    if value is None or value == "" or value == [] or value == {}:
        return None
    if kind in ("$", "m") and isinstance(value, (int, float)):
        return f"${value:,.0f}" if kind == "$" else f"{value:,.2f}"
    if kind == "d":
        return str(value)[:10]
    if kind == "e":
        if isinstance(value, int) and not isinstance(value, bool):
            return (_EPOCH + timedelta(days=value)).isoformat()
        return str(value)[:10]
    if kind == "c":
        return str(len(value)) if isinstance(value, list) else str(value)
    if kind in ("l", "r") and isinstance(value, list):
        names = [
            str(x.get("name") or x.get("email") or x.get("id") or x.get("_id") or "")
            if isinstance(x, dict) and kind == "r"
            else str(x)
            for x in value
        ]
        return ", ".join(n for n in names if n) or None
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


def _pick(entity: dict, key: str) -> Any:
    if "+" in key:
        return " ".join(str(entity[k]) for k in key.split("+") if entity.get(k)) or None
    return entity.get(key)


def _fmt_record(entity: Any, show: tuple[_Show, ...], *, detail: bool, extra: str = "") -> str:
    """A one-line (list) or multi-line (detail) view of a Planhat record."""
    if not isinstance(entity, dict):
        return str(entity)
    if detail:
        lines = []
        for label, key, kind in show:
            rendered = _render(_pick(entity, key), kind)
            lines.append(f"{label}: {rendered if rendered is not None else 'N/A'}")
        if extra:
            lines.append(extra)
        lines.append(f"Custom: {entity.get('custom') or {}}")
        lines.append(f"ID: {entity.get('_id', '')}")
        return "\n".join(lines)
    parts = []
    for label, key, kind in show:
        rendered = _render(_pick(entity, key), kind)
        value = rendered if rendered is not None else "?"
        parts.append(f"{label}: {value}" if label else value)
    parts.append(f"ID: {entity.get('_id', '')}")
    return " | ".join(parts)


def _fmt_invoice_lines(invoice: dict) -> str:
    lines = invoice.get("lineItems")
    if not isinstance(lines, list) or not lines:
        return ""
    rows = []
    for ln in lines:
        if not isinstance(ln, dict):
            continue
        rows.append(
            f"  - {ln.get('product', '?')} | Amount: {ln.get('amount', '?')} "
            f"| From: {_render(ln.get('dateFrom'), 'e') or '?'}"
        )
    return "Invoice lines:\n" + "\n".join(rows) if rows else ""


@dataclass(frozen=True)
class _Field:
    """One argument of a create tool and the Planhat key it fills.

    ``kind``: ``string``, ``number``, ``integer``, ``boolean``, ``strings`` (a
    list of strings), ``day`` (an ISO date sent as days since 1970-01-01),
    ``json`` (a JSON text sent as the object it holds) or ``entries`` (record
    ids sent as ``[{"_id": id}]``). ``ref`` names the record a required-looking
    id points at, so a placeholder fails fast.
    """

    arg: str
    key: str
    desc: str
    kind: str = "string"
    required: bool = False
    enum: tuple[str, ...] = ()
    ref: str = ""
    ref_hint: str = ""


@dataclass(frozen=True)
class _Resource:
    noun: str  # "line item": tool names use "line_item"
    plural: str  # "line items"
    route: str  # path under the base URL
    line: tuple[_Show, ...] = ()
    detail: tuple[_Show, ...] = ()
    ops: tuple[str, ...] = ("list", "get", "create", "update")
    list_desc: str = ""
    get_desc: str = ""
    create_desc: str = ""
    update_fields: str = ""
    update_example: str = ""
    create: tuple[_Field, ...] = ()
    # (tool argument, query parameter, description): a list filter Planhat runs.
    filters: tuple[tuple[str, str, str], ...] = ()
    company_filter: bool = True
    # (tool argument, record key, description): a list filter run here, on a
    # wide page, because the endpoint has no such parameter.
    local_filters: tuple[tuple[str, str, str], ...] = ()
    max_count: int = 2000
    sort: str = ""
    detail_extra: Callable[[dict], str] | None = None
    # How the record reads in a sentence when ``noun`` alone does not.
    label: str = ""
    plural_label: str = ""
    # Retention order under a tool-count cap: 1 standard, 2 extended.
    priority: int = 2
    check_create: Callable[[dict[str, Any]], str | None] | None = None

    @property
    def text(self) -> str:
        return self.label or self.noun

    @property
    def plural_text(self) -> str:
        return self.plural_label or self.plural

    @property
    def cap(self) -> str:
        return self.text[:1].upper() + self.text[1:]

    @property
    def slug(self) -> str:
        return self.noun.replace(" ", "_")

    @property
    def plural_slug(self) -> str:
        return self.plural.replace(" ", "_")


def _deal_needs_a_key(payload: dict[str, Any]) -> str | None:
    if not any(payload.get(k) for k in ("name", "externalId", "sourceId")):
        return "Error: a Planhat deal needs a name, an external_id or a source_id besides its company_id."
    return None


_PRODUCT_TYPES = ("subscription", "fee")

_RESOURCES: tuple[_Resource, ...] = (
    _Resource(
        noun="deal",
        plural="deals",
        route="deals",
        line=(
            ("", "name", "t"),
            ("Stage", "stage", "t"),
            ("Owner ID", "ownerId", "t"),
            ("MRR", "mrr", "$"),
            ("ARR", "arr", "$"),
            ("Close", "closeDate", "d"),
            ("Company", "companyName", "t"),
        ),
        detail=(
            ("Name", "name", "t"),
            ("Company", "companyName", "t"),
            ("Company ID", "companyId", "t"),
            ("Stage", "stage", "t"),
            ("Owner ID", "ownerId", "t"),
            ("MRR", "mrr", "$"),
            ("ARR", "arr", "$"),
            ("Total", "total", "$"),
            ("Fees", "fees", "$"),
            ("Currency", "currency", "t"),
            ("Close Date", "closeDate", "d"),
            ("Renewal Date", "renewalDate", "d"),
            ("Start Date", "startDate", "d"),
            ("End Date", "endDate", "d"),
            ("Subscription line items", "subscriptionsCount", "t"),
            ("Active subscriptions", "activeSubscriptionsCount", "t"),
            ("Fee line items", "feesCount", "t"),
            ("External ID", "externalId", "t"),
            ("Source ID", "sourceId", "t"),
            ("Comment", "comment", "t"),
        ),
        list_desc=("List deals with name, stage, owner, MRR/ARR and close date. Filter by company."),
        get_desc=(
            "Get one deal by ID (or 'extid-EXTERNAL_ID' / 'srcid-SOURCE_ID'): "
            "stage, owner, amounts, dates calculated from its line items, number "
            "of line items, company and custom fields."
        ),
        create_desc=(
            "Create a deal for a company. Requires the company ID plus a name, an external ID or a source ID."
        ),
        update_fields=(
            "name, stage, ownerId, closeDate, comment, custom fields. The start "
            "and end dates cannot be set: they come from the line items"
        ),
        update_example='{"stage": "Negotiation", "closeDate": "2026-09-30"}',
        create=(
            _Field(
                "company_id",
                "companyId",
                "Planhat company _id",
                required=True,
                ref="company",
                ref_hint=_PH_COMPANY_HINT,
            ),
            _Field("name", "name", "Deal name"),
            _Field("stage", "stage", "Pipeline stage (e.g. Negotiation, Closed Won)"),
            _Field("owner_id", "ownerId", "Planhat user _id of the deal owner"),
            _Field("mrr", "mrr", "Monthly recurring revenue", kind="number"),
            _Field("total", "total", "Total contract value", kind="number"),
            _Field("currency", "currency", "Currency code, e.g. USD"),
            _Field("close_date", "closeDate", "Expected or actual close date, YYYY-MM-DD"),
            _Field("comment", "comment", "Free text comment"),
            _Field("external_id", "externalId", "Deal id in your own system"),
            _Field("source_id", "sourceId", "Deal id from an integration such as HubSpot"),
        ),
        check_create=_deal_needs_a_key,
    ),
    _Resource(
        noun="line item",
        plural="line items",
        route="lineitems",
        line=(
            ("Product", "productName", "t"),
            ("Type", "productType", "t"),
            ("Status", "status", "t"),
            ("MRR", "mrr", "$"),
            ("ARR", "arr", "$"),
            ("Value", "value", "$"),
            ("From", "fromDate", "d"),
            ("To", "toDate", "d"),
            ("Deal", "dealName", "t"),
        ),
        detail=(
            ("Deal", "dealName", "t"),
            ("Deal ID", "dealId", "t"),
            ("Company", "companyName", "t"),
            ("Product", "productName", "t"),
            ("Product ID", "productId", "t"),
            ("Type", "productType", "t"),
            ("Package", "package", "t"),
            ("Status", "status", "t"),
            ("From", "fromDate", "d"),
            ("To", "toDate", "d"),
            ("Fixed Period", "fixedPeriod", "t"),
            ("Auto Renews", "autoRenews", "t"),
            ("Length (months)", "length", "t"),
            ("MRR", "mrr", "$"),
            ("ARR", "arr", "$"),
            ("Value", "value", "$"),
            ("Currency", "currency", "t"),
            ("Renewal Date", "renewalDate", "d"),
            ("Renewal MRR", "renewalMrr", "$"),
            ("External ID", "externalId", "t"),
            ("Source ID", "sourceId", "t"),
        ),
        filters=(("deal_id", "dealId", "Deal ID to filter by (optional)"),),
        list_desc=(
            "List line items (subscriptions and fees of a deal) with product, "
            "type, MRR/ARR, value and from/to dates. Filter by company and/or deal."
        ),
        get_desc=(
            "Get one line item by ID (or 'extid-EXTERNAL_ID' / "
            "'srcid-SOURCE_ID'): deal, product, amounts, dates, fixed period "
            "and custom fields."
        ),
        create_desc=(
            "Create a line item on a deal. Requires the deal ID and the from "
            "date. A subscription needs an MRR (or ARR, or value), a fee needs "
            "a value."
        ),
        update_fields="fromDate, toDate, mrr, value, status, productId, custom fields",
        update_example='{"toDate": "2027-07-27", "mrr": 900}',
        create=(
            _Field(
                "deal_id",
                "dealId",
                "Planhat deal _id",
                required=True,
                ref="deal",
                ref_hint="list_planhat_deals",
            ),
            _Field("from_date", "fromDate", "Start date, YYYY-MM-DD", required=True),
            _Field("to_date", "toDate", "End date, YYYY-MM-DD"),
            _Field("mrr", "mrr", "Monthly recurring revenue", kind="number"),
            _Field("value", "value", "Total value (a fee's amount)", kind="number"),
            _Field("product_id", "productId", "Planhat product _id"),
            _Field(
                "product_type",
                "productType",
                "subscription (default) or fee",
                enum=_PRODUCT_TYPES,
            ),
            _Field(
                "status",
                "status",
                "ongoing (default), renewed or lost",
                enum=("ongoing", "renewed", "lost"),
            ),
            _Field("fixed_period", "fixedPeriod", "Whether it has a fixed end date", kind="boolean"),
            _Field("auto_renews", "autoRenews", "Whether it renews by itself", kind="boolean"),
            _Field("length", "length", "Length in months, instead of a to date", kind="number"),
            _Field("external_id", "externalId", "Line item id in your own system"),
            _Field("source_id", "sourceId", "Line item id from an integration"),
        ),
    ),
    _Resource(
        noun="product",
        plural="products",
        route="products",
        company_filter=False,
        line=(
            ("", "name", "t"),
            ("Type", "type", "t"),
            ("MRR", "mrr", "$"),
            ("Value", "value", "$"),
            ("Currency", "currency", "t"),
            ("External ID", "externalId", "t"),
        ),
        detail=(
            ("Name", "name", "t"),
            ("Type", "type", "t"),
            ("MRR", "mrr", "$"),
            ("ARR", "arr", "$"),
            ("Value", "value", "$"),
            ("Currency", "currency", "t"),
            ("Fixed Period", "fixedPeriod", "t"),
            ("Auto Renews", "autoRenews", "t"),
            ("Length (months)", "length", "t"),
            ("Packages", "packages", "l"),
            ("External ID", "externalId", "t"),
            ("Source ID", "sourceId", "t"),
        ),
        list_desc=("List the products of the Product Catalog with name, type, default MRR or value and currency."),
        get_desc=(
            "Get one product by ID (or 'extid-EXTERNAL_ID' / "
            "'srcid-SOURCE_ID'): name, type, default pricing and custom fields."
        ),
        create_desc="Create a product in the Product Catalog: name, type and default price.",
        update_fields="name, type, mrr, value, currency, custom fields",
        update_example='{"mrr": 500, "currency": "EUR"}',
        create=(
            _Field("name", "name", "Product name", required=True),
            _Field(
                "product_type",
                "type",
                "subscription (default) or fee",
                enum=_PRODUCT_TYPES,
            ),
            _Field("mrr", "mrr", "Default monthly recurring revenue", kind="number"),
            _Field("value", "value", "Default value (a fee's amount)", kind="number"),
            _Field("currency", "currency", "Default currency code"),
            _Field("fixed_period", "fixedPeriod", "Fixed end date by default", kind="boolean"),
            _Field("auto_renews", "autoRenews", "Renews by default", kind="boolean"),
            _Field("external_id", "externalId", "Product id in your own system"),
            _Field("source_id", "sourceId", "Product id from an integration"),
        ),
    ),
    _Resource(
        noun="invoice",
        plural="invoices",
        route="invoices",
        line=(
            ("Invoice", "invoiceNo", "t"),
            ("Status", "status", "t"),
            ("Total", "amountTotal", "m"),
            ("Currency", "currency", "t"),
            ("Date", "invoiceDate", "e"),
            ("Due", "dueDate", "e"),
            ("Paid", "paidDate", "e"),
            ("Company", "cName", "t"),
        ),
        detail=(
            ("Invoice", "invoiceNo", "t"),
            ("Status", "status", "t"),
            ("Company", "cName", "t"),
            ("Company ID", "cId", "t"),
            ("Total", "amountTotal", "m"),
            ("Currency", "currency", "t"),
            ("Invoice Date", "invoiceDate", "e"),
            ("Due Date", "dueDate", "e"),
            ("Paid Date", "paidDate", "e"),
            ("Invoice Cycle", "invoiceCycle", "t"),
            ("Emails", "emails", "l"),
            ("External ID", "extId", "t"),
            ("Source ID", "sourceId", "t"),
        ),
        detail_extra=_fmt_invoice_lines,
        list_desc=(
            "List invoices with number, status, total, currency, invoice, due and paid dates. Filter by company."
        ),
        get_desc=(
            "Get one invoice by ID: total, status, dates, paid date, invoice "
            "lines (product, amount, period) and custom fields."
        ),
        create_desc=("Create an invoice for a company with its dates (YYYY-MM-DD), currency, total and invoice lines."),
        update_fields="status, paidDate, amountTotal, dueDate, custom fields (dates are days since 1970-01-01)",
        update_example='{"status": "paid", "paidDate": 20800}',
        create=(
            _Field(
                "company_id",
                "cId",
                "Planhat company _id",
                required=True,
                ref="company",
                ref_hint=_PH_COMPANY_HINT,
            ),
            _Field("currency", "currency", "Currency code, e.g. USD"),
            _Field("invoice_date", "invoiceDate", "Invoice date, YYYY-MM-DD", kind="day"),
            _Field("due_date", "dueDate", "Due date, YYYY-MM-DD", kind="day"),
            _Field("paid_date", "paidDate", "Paid date, YYYY-MM-DD", kind="day"),
            _Field("amount_total", "amountTotal", "Invoice total", kind="number"),
            _Field(
                "line_items_json",
                "lineItems",
                'JSON array of invoice lines, e.g. [{"product": "Onboarding", "amount": 10000}] '
                "(dateFrom is days since 1970-01-01)",
                kind="json",
            ),
            _Field("external_id", "extId", "Invoice id in your own system"),
            _Field("source_id", "sourceId", "Invoice id from an integration"),
        ),
    ),
    _Resource(
        noun="sale",
        plural="sales",
        route="sales",
        line=(
            ("", "product", "t"),
            ("Value", "value", "m"),
            ("Currency", "_currency", "t"),
            ("Date", "salesDate", "d"),
            ("Company", "companyName", "t"),
        ),
        detail=(
            ("Product", "product", "t"),
            ("Value", "value", "m"),
            ("Currency", "_currency", "t"),
            ("Date", "salesDate", "d"),
            ("Company", "companyName", "t"),
            ("Company ID", "companyId", "t"),
            ("External ID", "externalId", "t"),
            ("Source ID", "sourceId", "t"),
        ),
        list_desc=("List one-off sales (non-recurring revenue) with value, currency, date, product and company."),
        get_desc="Get one sale by ID: value, currency, date, product, company and custom fields.",
        create_desc="Create a one-off sale for a company: value, currency, date and product.",
        update_fields="value, _currency, salesDate, product, custom fields",
        update_example='{"value": 2500, "product": "Onboarding"}',
        create=(
            _Field(
                "company_id",
                "companyId",
                "Planhat company _id",
                required=True,
                ref="company",
                ref_hint=_PH_COMPANY_HINT,
            ),
            _Field("sales_date", "salesDate", "Sale date, YYYY-MM-DD", required=True),
            _Field("value", "value", "Sale value", kind="number", required=True),
            _Field("currency", "_currency", "Currency code, e.g. USD", required=True),
            _Field("product", "product", "Product name"),
            _Field("external_id", "externalId", "Sale id in your own system"),
            _Field("source_id", "sourceId", "Sale id from an integration"),
        ),
    ),
    _Resource(
        noun="churn",
        plural="churn",
        label="churn record",
        plural_label="churn records",
        route="churn",
        line=(
            ("Churn date", "churnDate", "d"),
            ("Reasons", "reasons", "l"),
            ("Value", "value", "m"),
            ("Currency", "currency", "t"),
            ("Comment", "comment", "t"),
            ("Company", "companyName", "t"),
        ),
        detail=(
            ("Company", "companyName", "t"),
            ("Company ID", "companyId", "t"),
            ("Churn Date", "churnDate", "d"),
            ("Reasons", "reasons", "l"),
            ("Value", "value", "m"),
            ("Currency", "currency", "t"),
            ("Products", "products", "l"),
            ("Comment", "comment", "t"),
        ),
        list_desc=("List churn records with churn date, reasons, value, currency and comment. Filter by company."),
        get_desc="Get one churn record by ID: date, reasons, value, products, comment and custom fields.",
        create_desc="Log a churn record for a company: date, reasons, value, currency and comment.",
        update_fields="churnDate, reasons, value, currency, comment, custom fields",
        update_example='{"reasons": ["Budget cuts"], "comment": "May return"}',
        create=(
            _Field(
                "company_id",
                "companyId",
                "Planhat company _id",
                required=True,
                ref="company",
                ref_hint=_PH_COMPANY_HINT,
            ),
            _Field("churn_date", "churnDate", "Churn date, YYYY-MM-DD"),
            _Field("reasons", "reasons", "Churn reasons", kind="strings"),
            _Field("value", "value", "Churned value", kind="number"),
            _Field("currency", "currency", "Currency code, e.g. USD"),
            _Field("comment", "comment", "Free text comment"),
        ),
    ),
    _Resource(
        noun="nps",
        plural="nps",
        label="NPS response",
        plural_label="NPS responses",
        route="nps",
        line=(
            ("Score", "score", "t"),
            ("Type", "scoreType", "t"),
            ("Comment", "comment", "t"),
            ("Email", "email", "t"),
            ("Answered", "dateAnswered", "d"),
            ("Source", "source", "t"),
        ),
        detail=(
            ("Score", "score", "t"),
            ("Score Type", "scoreType", "t"),
            ("Comment", "comment", "t"),
            ("Email", "email", "t"),
            ("Enduser ID", "euId", "t"),
            ("Company ID", "cId", "t"),
            ("Campaign ID", "campaignId", "t"),
            ("Sent", "dateSent", "d"),
            ("Answered", "dateAnswered", "d"),
            ("Source", "source", "t"),
            ("Source ID", "sourceId", "t"),
        ),
        filters=(
            (
                "expiry_days",
                "npsExpiryDay",
                "Only NPS answered in the last N days (Planhat's default is 360)",
            ),
        ),
        list_desc=(
            "List NPS responses with score (0-10), type, comment, end user "
            "email, date answered and source. Filter by company."
        ),
        get_desc=(
            "Get one NPS response by ID: score, score type "
            "(promoter/passive/detractor), comment, end user, campaign and dates."
        ),
        create_desc="Record an NPS response. Requires the end user's email and the score.",
        update_fields="score, comment, dateAnswered, dateSent, custom fields",
        update_example='{"score": 9, "comment": "Great support"}',
        max_count=10000,
        create=(
            _Field("email", "email", "Email of the end user who answered", required=True),
            _Field("score", "score", "Score, 0 to 10", kind="integer", required=True),
            _Field("comment", "comment", "Free text comment"),
            _Field("date_answered", "dateAnswered", "Answer date, YYYY-MM-DD"),
            _Field("source", "source", "Where the response comes from"),
            _Field("source_id", "sourceId", "Response id in the source system"),
        ),
    ),
    _Resource(
        noun="asset",
        plural="assets",
        priority=1,
        route="assets",
        ops=("get", "create", "update"),
        detail=(
            ("Name", "name", "t"),
            ("Company", "companyName", "t"),
            ("Company ID", "companyId", "t"),
            ("Status", "status", "t"),
            ("Value", "value", "$"),
            ("Currency", "_currency", "t"),
            ("Serial Number", "serialNumber", "t"),
            ("Install Date", "installDate", "d"),
            ("Owner", "ownerName", "t"),
            ("Owner ID", "ownerId", "t"),
            ("External ID", "externalId", "t"),
            ("Source ID", "sourceId", "t"),
        ),
        get_desc=(
            "Get one asset (product instance) by ID: name, company, status, "
            "value, install date, external ID and custom fields."
        ),
        create_desc="Create an asset (product instance) for a company. Requires name and company ID.",
        update_fields="name, status, value, installDate, externalId, custom fields",
        update_example='{"status": "active", "externalId": "inst-42"}',
        create=(
            _Field(
                "company_id",
                "companyId",
                "Planhat company _id",
                required=True,
                ref="company",
                ref_hint=_PH_COMPANY_HINT,
            ),
            _Field("name", "name", "Asset name", required=True),
            _Field("serial_number", "serialNumber", "Serial number"),
            _Field("value", "value", "Asset value", kind="number"),
            _Field("currency", "_currency", "Currency code"),
            _Field("install_date", "installDate", "Install date, YYYY-MM-DD"),
            _Field("status", "status", "Asset status"),
            _Field("owner_id", "ownerId", "Planhat user _id of the owner"),
            _Field("external_id", "externalId", "Asset id in your own system"),
        ),
    ),
    _Resource(
        noun="issue",
        plural="issues",
        route="issues",
        line=(
            ("", "title", "t"),
            ("Status", "status", "t"),
            ("Priority", "priority", "t"),
            ("Companies", "companies", "r"),
            ("Source", "source", "t"),
        ),
        detail=(
            ("Title", "title", "t"),
            ("Description", "description", "t"),
            ("Status", "status", "t"),
            ("Priority", "priority", "t"),
            ("Source", "source", "t"),
            ("Source URL", "sourceUrl", "t"),
            ("Companies", "companies", "r"),
            ("Endusers", "endusers", "r"),
            ("Conversation IDs", "conversationIds", "l"),
            ("MRR combined", "mrrCombined", "$"),
            ("ARR combined", "arrCombined", "$"),
            ("Archived", "archived", "t"),
            ("Created", "createdAt", "d"),
            ("Updated", "updatedAt", "d"),
        ),
        list_desc=(
            "List product issues (bugs, feature requests, e.g. from Jira) with "
            "title, status, priority and linked companies. Filter by company."
        ),
        get_desc=("Get one issue by ID: title, description, status, linked companies, end users and conversations."),
        create_desc=(
            "Create an issue and link it to companies and end users. Requires a title; company IDs are recommended."
        ),
        update_fields="title, description, status, priority, companyIds, enduserIds, custom fields",
        update_example='{"status": "Closed", "companyIds": ["61006bc89a3e0b702ed8ea49"]}',
        create=(
            _Field("title", "title", "Issue title", required=True),
            _Field("company_ids", "companyIds", "Planhat company _ids to link", kind="strings"),
            _Field("enduser_ids", "enduserIds", "Planhat enduser _ids to link", kind="strings"),
            _Field("description", "description", "Issue description"),
            _Field("status", "status", "Issue status, e.g. Open"),
            _Field("priority", "priority", "Issue priority"),
            _Field("source", "source", "System the issue comes from, e.g. Jira"),
            _Field("source_url", "sourceUrl", "URL of the issue in its source"),
            _Field("source_id", "sourceId", "Issue id in its source"),
        ),
    ),
    _Resource(
        noun="project",
        plural="projects",
        route="projects",
        line=(
            ("", "name", "t"),
            ("Company", "companyName", "t"),
            ("Start", "startDate", "d"),
            ("End", "endDate", "d"),
            ("MRR", "mrr", "$"),
        ),
        detail=(
            ("Name", "name", "t"),
            ("Company", "companyName", "t"),
            ("Company ID", "companyId", "t"),
            ("Start Date", "startDate", "d"),
            ("End Date", "endDate", "d"),
            ("MRR", "mrr", "$"),
            ("ARR", "arr", "$"),
            ("NRR", "nrr", "$"),
            ("Currency", "currency", "t"),
            ("External ID", "externalId", "t"),
            ("Source ID", "sourceId", "t"),
        ),
        list_desc=(
            "List projects (e.g. onboarding, implementation) with name, company, dates and MRR. Filter by company."
        ),
        get_desc="Get one project by ID: name, company, dates, revenue and custom fields.",
        create_desc="Create a project for a company: name, start and end dates.",
        update_fields="name, startDate, endDate, mrr, currency, custom fields",
        update_example='{"endDate": "2027-01-31"}',
        create=(
            _Field(
                "company_id",
                "companyId",
                "Planhat company _id",
                required=True,
                ref="company",
                ref_hint=_PH_COMPANY_HINT,
            ),
            _Field("name", "name", "Project name", required=True),
            _Field("start_date", "startDate", "Start date, YYYY-MM-DD"),
            _Field("end_date", "endDate", "End date, YYYY-MM-DD"),
            _Field("mrr", "mrr", "Monthly recurring revenue", kind="number"),
            _Field("currency", "currency", "Currency code"),
            _Field("external_id", "externalId", "Project id in your own system"),
        ),
    ),
    _Resource(
        noun="objective",
        plural="objectives",
        route="objectives",
        line=(
            ("", "name", "t"),
            ("Health", "health", "t"),
            ("Company", "companyName", "t"),
        ),
        detail=(
            ("Name", "name", "t"),
            ("Health", "health", "t"),
            ("Company", "companyName", "t"),
            ("Company ID", "companyId", "t"),
            ("External ID", "externalId", "t"),
            ("Source ID", "sourceId", "t"),
        ),
        list_desc=("List customer objectives (success plan goals) with name, health and company. Filter by company."),
        get_desc="Get one objective by ID: name, health, company and custom fields.",
        create_desc="Create an objective (success plan goal) for a company.",
        update_fields="name, health, custom fields",
        update_example='{"health": 3, "name": "Adopt the API"}',
        create=(
            _Field(
                "company_id",
                "companyId",
                "Planhat company _id",
                required=True,
                ref="company",
                ref_hint=_PH_COMPANY_HINT,
            ),
            _Field("name", "name", "Objective name", required=True),
            _Field("health", "health", "Objective health", kind="number"),
            _Field("external_id", "externalId", "Objective id in your own system"),
        ),
    ),
    _Resource(
        noun="campaign",
        plural="campaigns",
        route="campaigns",
        line=(
            ("", "name", "t"),
            ("Purpose", "campaignPurpose", "t"),
            ("Company", "companyName", "t"),
        ),
        detail=(
            ("Name", "name", "t"),
            ("Purpose", "campaignPurpose", "t"),
            ("Company", "companyName", "t"),
            ("Company ID", "companyId", "t"),
            ("External ID", "externalId", "t"),
            ("Source ID", "sourceId", "t"),
        ),
        list_desc="List campaigns with name, purpose and company. Filter by company.",
        get_desc="Get one campaign by ID: name, purpose, company and custom fields.",
        create_desc="Create a campaign for a company: name and purpose.",
        update_fields="name, campaignPurpose, custom fields",
        update_example='{"name": "Q4 renewal push"}',
        create=(
            _Field(
                "company_id",
                "companyId",
                "Planhat company _id",
                required=True,
                ref="company",
                ref_hint=_PH_COMPANY_HINT,
            ),
            _Field("name", "name", "Campaign name", required=True),
            _Field("campaign_purpose", "campaignPurpose", "What the campaign is for"),
            _Field("external_id", "externalId", "Campaign id in your own system"),
        ),
    ),
    _Resource(
        noun="time entry",
        plural="time entries",
        route="timeentries",
        line=(
            ("Date", "date", "d"),
            ("Hours", "hours", "t"),
            ("Billable", "isBillable", "t"),
            ("Description", "description", "t"),
            ("Assigned", "assignedId", "t"),
            ("Timesheet", "timesheetStatus", "t"),
        ),
        detail=(
            ("Date", "date", "d"),
            ("Hours", "hours", "t"),
            ("Description", "description", "t"),
            ("Billable", "isBillable", "t"),
            ("Billing Code", "billingCode", "t"),
            ("Time Off", "isTimeOff", "t"),
            ("Company ID", "companyId", "t"),
            ("Assigned Model", "assignedModel", "t"),
            ("Assigned ID", "assignedId", "t"),
            ("Timesheet Status", "timesheetStatus", "t"),
            ("Timesheet ID", "timesheetId", "t"),
            ("Currency", "currency", "t"),
            ("Billable Rate", "billableRate", "m"),
            ("Total Billed", "totalBilled", "m"),
            ("Total Cost", "totalCost", "m"),
        ),
        list_desc=(
            "List time entries (hours logged) with date, hours, description, "
            "assignee and timesheet status. Filter by company."
        ),
        get_desc="Get one time entry by ID: date, hours, billing, assignee and timesheet.",
        create_desc=(
            "Log a time entry: date and hours (0.1 to 24), optionally a company "
            "and a description. It is assigned to the caller unless told otherwise."
        ),
        update_fields="date, hours, description, isBillable, billingCode, companyId, custom fields",
        update_example='{"hours": 3.5, "description": "Workshop"}',
        create=(
            _Field("date", "date", "Day worked, YYYY-MM-DD", required=True),
            _Field("hours", "hours", "Hours worked, 0.1 to 24", kind="number", required=True),
            _Field(
                "company_id",
                "companyId",
                "Planhat company _id the time is spent on",
                ref="company",
                ref_hint=_PH_COMPANY_HINT,
            ),
            _Field("description", "description", "What was done"),
            _Field("is_billable", "isBillable", "Whether it is billable", kind="boolean"),
            _Field("billing_code", "billingCode", "Billing code"),
            _Field("is_time_off", "isTimeOff", "Whether it is time off", kind="boolean"),
            _Field("assigned_model", "assignedModel", "Model the time is assigned to (default User)"),
            _Field("assigned_id", "assignedId", "_id of the record the time is assigned to"),
        ),
    ),
    _Resource(
        noun="timesheet",
        plural="timesheets",
        route="timesheets",
        company_filter=False,
        line=(
            ("Status", "status", "t"),
            ("From", "dateFrom", "e"),
            ("To", "dateTo", "e"),
            ("Assigned", "assignedId", "t"),
            ("Entries", "timeEntries", "c"),
        ),
        detail=(
            ("Status", "status", "t"),
            ("From", "dateFrom", "e"),
            ("To", "dateTo", "e"),
            ("Assigned Model", "assignedModel", "t"),
            ("Assigned ID", "assignedId", "t"),
            ("Approved By", "approvedBy", "t"),
            ("Approval Date", "dateOfApproval", "d"),
            ("Entries", "timeEntries", "l"),
        ),
        list_desc=("List timesheets with assignee, period and status (submitted, approved, returned)."),
        get_desc="Get one timesheet by ID with its period, status and time entry IDs.",
        create_desc=(
            "Create a timesheet for a user over a period, from existing time entries. It starts as submitted."
        ),
        update_fields="status (submitted, approved, returned), dateFrom, dateTo, timeEntries (dates are days since 1970-01-01)",
        update_example='{"status": "approved"}',
        create=(
            _Field("assigned_id", "assignedId", "_id of the user the timesheet belongs to"),
            _Field("assigned_model", "assignedModel", "Model it belongs to (User)"),
            _Field("date_from", "dateFrom", "First day, YYYY-MM-DD", kind="day"),
            _Field("date_to", "dateTo", "Last day, YYYY-MM-DD", kind="day"),
            _Field("time_entry_ids", "timeEntries", "_ids of the time entries it holds", kind="entries"),
        ),
    ),
    _Resource(
        noun="user",
        plural="users",
        route="users",
        company_filter=False,
        max_count=10000,
        line=(
            ("", "firstName+lastName", "t"),
            ("Email", "email", "t"),
            ("Nickname", "nickName", "t"),
            ("Roles", "roles", "l"),
            ("Inactive", "inactive", "t"),
        ),
        detail=(
            ("Name", "firstName+lastName", "t"),
            ("Nickname", "nickName", "t"),
            ("Email", "email", "t"),
            ("Roles", "roles", "l"),
            ("Inactive", "inactive", "t"),
            ("Hidden", "isHidden", "t"),
            ("External ID", "externalId", "t"),
            ("Managers", "managers", "l"),
            ("Teams", "teams", "l"),
            ("Created", "createdAt", "d"),
        ),
        list_desc=(
            "List Planhat team members (CSMs, owners) with name, email, "
            "nickname, roles and active status. Use it to turn owner IDs into names."
        ),
        get_desc="Get one team member by ID: name, email, roles, teams and managers.",
        create_desc=("Create a team member. Requires first name, last name, nickname and email."),
        update_fields="firstName, lastName, nickName, roles, inactive",
        update_example='{"inactive": true}',
        create=(
            _Field("first_name", "firstName", "First name", required=True),
            _Field("last_name", "lastName", "Last name", required=True),
            _Field("nickname", "nickName", "Nickname", required=True),
            _Field("email", "email", "Email", required=True),
            _Field("roles", "roles", "Roles", kind="strings"),
            _Field("external_id", "externalId", "User id in your own system"),
        ),
    ),
    _Resource(
        noun="custom field",
        plural="custom fields",
        route="customfields",
        company_filter=False,
        local_filters=(
            (
                "object",
                "parent",
                "Object the field belongs to, e.g. company, enduser, deal (optional)",
            ),
        ),
        line=(
            ("", "name", "t"),
            ("Object", "parent", "t"),
            ("Type", "type", "t"),
            ("Formula", "isFormula", "t"),
            ("Hidden", "isHidden", "t"),
            ("Locked", "isLocked", "t"),
            ("Mandatory", "isMandatory", "t"),
        ),
        detail=(
            ("Name", "name", "t"),
            ("Object", "parent", "t"),
            ("Type", "type", "t"),
            ("List Values", "listValues", "l"),
            ("Formula", "formula", "t"),
            ("Featured", "isFeatured", "t"),
            ("Hidden", "isHidden", "t"),
            ("Locked", "isLocked", "t"),
            ("Mandatory", "isMandatory", "t"),
            ("Shared", "isShared", "t"),
            ("Number Format", "numberFormat", "t"),
        ),
        list_desc=(
            "List custom field definitions: name, object, type and hidden, "
            "locked and mandatory flags. Filter by object (company, enduser, deal...)."
        ),
        get_desc="Get one custom field definition by ID: type, list values, formula and flags.",
        create_desc=(
            "Create a custom field on an object. Requires name, object and "
            "type (number, text, rich text, checkbox, day, date, list, "
            "multipicklist, team member, team members, rating, phone, email, "
            "enduser, endusers, url)."
        ),
        update_fields="name, listValues, isHidden, isLocked, isMandatory, isFeatured",
        update_example='{"isHidden": true}',
        create=(
            _Field("name", "name", "Field name", required=True),
            _Field("object", "parent", "Object it belongs to, e.g. company, enduser, deal", required=True),
            _Field("type", "type", "Field type, e.g. number, text, list, date", required=True),
            _Field("list_values", "listValues", "Options of a list or multipicklist field", kind="strings"),
            _Field("is_featured", "isFeatured", "Show it in the object's detail view", kind="boolean"),
            _Field("is_hidden", "isHidden", "Hide it from every view", kind="boolean"),
            _Field("is_locked", "isLocked", "Make it read-only in the app", kind="boolean"),
            _Field("is_mandatory", "isMandatory", "Require it to create the object", kind="boolean"),
        ),
    ),
    _Resource(
        noun="license",
        plural="licenses",
        priority=1,
        route="licenses",
        ops=("get", "create", "update"),
        detail=(
            ("Product", "product", "t"),
            ("Company", "companyName", "t"),
            ("Company ID", "companyId", "t"),
            ("From", "fromDate", "d"),
            ("To", "toDate", "d"),
            ("Fixed Period", "fixedPeriod", "t"),
            ("Auto Renews", "autoRenews", "t"),
            ("MRR", "mrr", "$"),
            ("ARR", "arr", "$"),
            ("Value", "value", "$"),
            ("Currency", "_currency", "t"),
            ("Renewal Status", "renewalStatus", "t"),
            ("Renewal Date", "renewalDate", "d"),
            ("Days to Renewal", "renewalDaysFromNow", "t"),
            ("Renewal Period", "renewalPeriod", "t"),
            ("External ID", "externalId", "t"),
            ("Source ID", "sourceId", "t"),
        ),
        get_desc=(
            "Get one license by ID: product, MRR/ARR, value, from and to dates, "
            "fixed period, renewal status, company and custom fields."
        ),
        create_desc=(
            "Create a license (subscription) for a company: product, MRR or value, from and to dates, fixed period."
        ),
        update_fields="product, mrr, value, fromDate, toDate, renewalStatus, custom fields",
        update_example='{"toDate": "2027-07-27", "renewalStatus": "renewed"}',
        create=(
            _Field(
                "company_id",
                "companyId",
                "Planhat company _id",
                required=True,
                ref="company",
                ref_hint=_PH_COMPANY_HINT,
            ),
            _Field("from_date", "fromDate", "Start date, YYYY-MM-DD", required=True),
            _Field("to_date", "toDate", "End date, YYYY-MM-DD"),
            _Field("product", "product", "Product name"),
            _Field("mrr", "mrr", "Monthly recurring revenue", kind="number"),
            _Field("value", "value", "Total value", kind="number"),
            _Field("currency", "_currency", "Currency code, e.g. USD"),
            _Field("fixed_period", "fixedPeriod", "Whether it has a fixed end date", kind="boolean"),
            _Field("auto_renews", "autoRenews", "Whether it renews by itself", kind="boolean"),
            _Field("renewal_period", "renewalPeriod", "Renewal period in months", kind="integer"),
            _Field("external_id", "externalId", "License id in your own system"),
        ),
    ),
    _Resource(
        noun="opportunity",
        plural="opportunities",
        priority=1,
        route="opportunities",
        ops=("get",),
        detail=(
            ("Title", "title", "t"),
            ("Company", "companyName", "t"),
            ("Company ID", "companyId", "t"),
            ("Sales Stage", "salesStage", "t"),
            ("Status", "status", "t"),
            ("MRR", "mrr", "$"),
            ("ARR", "arr", "$"),
            ("NRR", "nrr", "$"),
            ("Currency", "_currency", "t"),
            ("Deal Date", "dealDate", "d"),
            ("Close Date", "closeDate", "d"),
            ("Landing Date", "landingDate", "d"),
            ("Contract Length", "contractLength", "t"),
            ("Owner ID", "ownerId", "t"),
            ("External ID", "externalId", "t"),
            ("Source ID", "sourceId", "t"),
        ),
        get_desc=(
            "Get one opportunity by ID: title, sales stage, status, "
            "MRR/ARR/NRR, close date, owner, company and custom fields."
        ),
    ),
    _Resource(
        noun="task",
        plural="tasks",
        priority=1,
        route="tasks",
        ops=("get",),
        detail=(
            ("Title", "action", "t"),
            ("Description", "description", "t"),
            ("Status", "status", "t"),
            ("Archived", "isArchived", "t"),
            ("Type", "mainType", "t"),
            ("Start", "startTime", "d"),
            ("Due", "endTime", "d"),
            ("Done", "dateDone", "d"),
            ("Owner", "ownerName", "t"),
            ("Owner ID", "ownerId", "t"),
            ("Company", "companyName", "t"),
            ("Company ID", "companyId", "t"),
            ("Endusers", "endusers", "r"),
            ("Repeat", "repeat", "t"),
        ),
        get_desc=(
            "Get one task by ID: title, full description, owner, status, start "
            "and due dates, company, linked end users and custom fields."
        ),
    ),
    _Resource(
        noun="conversation",
        plural="conversations",
        route="conversations",
        ops=("update",),
        update_fields="subject, description, type, date, tags, endusers, custom fields",
        update_example='{"subject": "QBR notes", "tags": ["qbr"]}',
    ),
)

# The objects the bulk upsert and the delete reach, by the name the tool takes.
# One table: a model absent here is refused before any request leaves.
_BULK_MODELS: dict[str, str] = {
    "company": "companies",
    "enduser": "endusers",
    "conversation": "conversations",
    "task": "tasks",
    "opportunity": "opportunities",
    "license": "licenses",
    "asset": "assets",
    "ticket": "tickets",
    "deal": "deals",
    "line_item": "lineitems",
    "product": "products",
    "invoice": "invoices",
    "sale": "sales",
    "churn": "churn",
    "nps": "nps",
    "issue": "issues",
    "project": "projects",
    "objective": "objectives",
    "campaign": "campaigns",
    "time_entry": "timeentries",
    "timesheet": "timesheets",
}
_DELETE_MODELS: dict[str, str] = {**_BULK_MODELS, "custom_field": "customfields"}
_BULK_MAX_RECORDS = 5000


def _path_id(raw_id: str) -> str:
    """A record id as one URL path segment, so it can never add a segment."""
    return quote(raw_id, safe="")


def _load_json(raw: Any, arg: str, shape: type) -> tuple[Any, str | None]:
    """Parse a JSON argument that must hold an object (or an array)."""
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return None, f"Error: {arg} must be valid JSON."
    if not isinstance(value, shape):
        want = "object" if shape is dict else "array"
        return None, f"Error: {arg} must be a JSON {want}."
    return value, None


def _to_epoch_day(raw: Any, arg: str) -> tuple[int | None, str | None]:
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw, None
    try:
        parsed = date.fromisoformat(str(raw).strip()[:10])
    except ValueError:
        return None, f"Error: {arg} must be an ISO date (YYYY-MM-DD)."
    return (parsed - _EPOCH).days, None


def _coerce(field: _Field, raw: Any) -> tuple[Any, str | None]:
    """Turn one tool argument into the value Planhat expects."""
    kind = field.kind
    if kind == "day":
        return _to_epoch_day(raw, field.arg)
    if kind == "json":
        return _load_json(raw, field.arg, list)
    if kind in ("strings", "entries"):
        if isinstance(raw, str):
            items = [s.strip() for s in raw.split(",") if s.strip()]
        elif isinstance(raw, list):
            items = [str(s).strip() for s in raw if str(s).strip()]
        else:
            return None, f"Error: {field.arg} must be a list of strings."
        return ([{"_id": s} for s in items] if kind == "entries" else items), None
    if kind in ("number", "integer"):
        if isinstance(raw, bool):
            return None, f"Error: {field.arg} must be a number."
        try:
            number = float(raw)
        except (TypeError, ValueError):
            return None, f"Error: {field.arg} must be a number."
        return (int(number) if kind == "integer" or number.is_integer() else number), None
    if kind == "boolean":
        if isinstance(raw, bool):
            return raw, None
        if str(raw).strip().lower() in ("true", "false"):
            return str(raw).strip().lower() == "true", None
        return None, f"Error: {field.arg} must be true or false."
    text = str(raw).strip()
    if field.enum and text not in field.enum:
        return None, f"Error: {field.arg} must be one of {', '.join(field.enum)}."
    return text, None


def _field_schema(field: _Field) -> dict[str, Any]:
    if field.kind == "number":
        schema: dict[str, Any] = {"type": "number"}
    elif field.kind == "integer":
        schema = {"type": "integer"}
    elif field.kind == "boolean":
        schema = {"type": "boolean"}
    elif field.kind in ("strings", "entries"):
        schema = {"type": "array", "items": {"type": "string"}}
    else:
        schema = {"type": "string"}
    schema["description"] = field.desc
    if field.enum:
        schema["enum"] = list(field.enum)
    return schema


def _fmt_upsert_result(data: Any, noun: str) -> str:
    """Summarise the answer of a Planhat bulk upsert, errors first."""
    if not isinstance(data, dict):
        return f"Error: unexpected Planhat answer to the {noun} upsert."
    errors = [
        f"{label}: {data[key]}"
        for key, label in (
            ("createdErrors", "create errors"),
            ("updatedErrors", "update errors"),
            ("permissionErrors", "permission errors"),
        )
        if data.get(key)
    ]
    summary = (
        f"Created: {data.get('created', 0)} | Updated: {data.get('updated', 0)} "
        f"| Unchanged: {data.get('nonupdates', 0)}"
    )
    ids = data.get("upsertedIds") or data.get("modified")
    parts = [summary]
    if ids:
        parts.append(f"IDs: {', '.join(str(i) for i in ids)}")
    if errors:
        return "Error: Planhat refused part of the " + noun + " upsert. " + " | ".join(parts + errors)
    return " | ".join(parts)


def _build_record_tools(headers: dict[str, str], executor: CallableToolExecutor) -> list[ToolDefinition]:
    """Register and describe the tools of the objects of ``_RESOURCES``."""
    tools: list[ToolDefinition] = []

    def make_list(res: _Resource) -> None:
        name = f"list_planhat_{res.plural_slug}"
        known = {"count"}
        if res.company_filter:
            known.add("company_id")
        known.update(arg for arg, _, _ in res.filters)
        known.update(arg for arg, _, _ in res.local_filters)

        async def list_records(**kwargs: Any) -> str:
            count = kwargs.get("count", 20)
            try:
                count = max(1, min(int(count), res.max_count))
            except (TypeError, ValueError):
                count = 20
            local = {
                key: str(kwargs[arg]).strip().lower()
                for arg, key, _ in res.local_filters
                if isinstance(kwargs.get(arg), str) and kwargs[arg].strip()
            }
            params: dict[str, str] = {"limit": str(min(max(count * 10, 200), res.max_count) if local else count)}
            if res.sort:
                params["sort"] = res.sort
            company_id = kwargs.get("company_id")
            if res.company_filter and isinstance(company_id, str) and company_id.strip():
                params["companyId"] = company_id.strip()
            for arg, query_key, _ in res.filters:
                value = kwargs.get(arg)
                if value not in (None, ""):
                    params[query_key] = str(value).strip()
            async with egress_client(timeout=30) as client:
                resp, err = await safe_request(
                    client,
                    "get",
                    f"{_BASE_URL}/{res.route}",
                    _PROVIDER,
                    f"list {res.plural_text}",
                    headers=headers,
                    params=params,
                )
                if err:
                    return err
                items = resp.json()
            if not isinstance(items, list):
                return f"Error: unexpected Planhat answer to the {res.text} list."
            if local:
                items = [
                    it
                    for it in items
                    if isinstance(it, dict) and all(str(it.get(k) or "").lower() == v for k, v in local.items())
                ][:count]
            return format_entity_list(
                items,
                lambda it: _fmt_record(it, res.line, detail=False),
                noun=res.text,
                plural=res.plural_text,
            )

        properties: dict[str, Any] = {
            "count": {
                "type": "integer",
                "default": 20,
                "description": f"Number of {res.plural_text} to return (max {res.max_count})",
            }
        }
        if res.company_filter:
            properties["company_id"] = {
                "type": "string",
                "description": "Company ID to filter by (optional)",
                "default": "",
            }
        for arg, _, desc in res.filters:
            properties[arg] = {
                "type": "integer" if arg == "expiry_days" else "string",
                "description": desc,
            }
        for arg, _, desc in res.local_filters:
            properties[arg] = {"type": "string", "description": desc, "default": ""}
        executor.register(name, _only(list_records, known))
        tools.append(
            ToolDefinition(
                name=name,
                effects=Effects.READ,
                description=res.list_desc,
                input_schema={"type": "object", "properties": properties, "required": []},
                source="integration:planhat",
                priority=2,
            )
        )

    def make_get(res: _Resource) -> None:
        name = f"get_planhat_{res.slug}"
        arg = f"{res.slug}_id"
        hint = f"list_planhat_{res.plural_slug}"
        if "list" not in res.ops:
            hint = {
                "opportunity": "list_planhat_opportunities",
                "task": "list_planhat_tasks",
                "asset": "list_planhat_assets",
                "license": "list_planhat_licenses",
            }.get(res.slug, hint)

        async def get_record(**kwargs: Any) -> str:
            record_id, id_error = _validate_planhat_id(kwargs.get(arg), res.text, hint, name)
            if id_error:
                return id_error
            async with egress_client(timeout=30) as client:
                resp, err = await safe_request(
                    client,
                    "get",
                    f"{_BASE_URL}/{res.route}/{_path_id(record_id)}",
                    _PROVIDER,
                    f"get {res.text}",
                    headers=headers,
                )
                if err:
                    return err
                data = resp.json()
            if not isinstance(data, dict):
                return f"Error: unexpected Planhat answer to the {res.text} read."
            return _fmt_record(
                data,
                res.detail,
                detail=True,
                extra=res.detail_extra(data) if res.detail_extra else "",
            )

        executor.register(name, _only(get_record, {arg}))
        tools.append(
            ToolDefinition(
                name=name,
                effects=Effects.READ,
                description=res.get_desc,
                input_schema={
                    "type": "object",
                    "properties": {
                        arg: {
                            "type": "string",
                            "description": f"Planhat {res.text} _id (as returned by {hint})",
                        }
                    },
                    "required": [arg],
                },
                source="integration:planhat",
                priority=res.priority,
            )
        )

    def make_create(res: _Resource) -> None:
        name = f"create_planhat_{res.slug}"
        fields = res.create
        known = {f.arg for f in fields} | {"custom_json"}

        async def create_record(**kwargs: Any) -> str:
            payload: dict[str, Any] = {}
            for f in fields:
                raw = kwargs.get(f.arg)
                if raw is None or (isinstance(raw, str) and not raw.strip()):
                    if f.required:
                        return f"Error: {f.arg} is required to create a Planhat {res.text}."
                    continue
                if f.ref:
                    raw, id_error = _validate_planhat_id(raw, f.ref, f.ref_hint, name)
                    if id_error:
                        return id_error
                value, err = _coerce(f, raw)
                if err:
                    return err
                payload[f.key] = value
            custom = kwargs.get("custom_json")
            if custom not in (None, ""):
                custom_obj, err = _load_json(custom, "custom_json", dict)
                if err:
                    return err
                payload["custom"] = custom_obj
            if res.check_create and (problem := res.check_create(payload)):
                return problem
            async with egress_client(timeout=30) as client:
                resp, err = await safe_request(
                    client,
                    "post",
                    f"{_BASE_URL}/{res.route}",
                    _PROVIDER,
                    f"create {res.text}",
                    headers=headers,
                    json=payload,
                )
                if err:
                    return err
                data = resp.json()
            created = data.get("_id", "") if isinstance(data, dict) else ""
            return f"{res.cap} created. ID: {created}"

        properties = {f.arg: _field_schema(f) for f in fields}
        properties["custom_json"] = {
            "type": "string",
            "description": 'JSON object of custom fields, e.g. {"Contract type": "Annual"} (optional)',
        }
        executor.register(name, _only(create_record, known))
        tools.append(
            ToolDefinition(
                name=name,
                effects=Effects.ADDS,
                description=res.create_desc,
                input_schema={
                    "type": "object",
                    "properties": properties,
                    "required": [f.arg for f in fields if f.required],
                },
                source="integration:planhat",
                priority=2,
            )
        )

    def make_update(res: _Resource) -> None:
        name = f"update_planhat_{res.slug}"
        arg = f"{res.slug}_id"

        async def update_record(**kwargs: Any) -> str:
            record_id, id_error = _validate_planhat_id(
                kwargs.get(arg), res.text, f"list_planhat_{res.plural_slug} or get_planhat_{res.slug}", name
            )
            if id_error:
                return id_error
            data, err = _load_json(kwargs.get("data_json"), "data_json", dict)
            if err:
                return err
            async with egress_client(timeout=30) as client:
                _, err = await safe_request(
                    client,
                    "put",
                    f"{_BASE_URL}/{res.route}/{_path_id(record_id)}",
                    _PROVIDER,
                    f"update {res.text}",
                    headers=headers,
                    json=data,
                )
                if err:
                    return err
            return f"{res.cap} {record_id} updated."

        executor.register(name, _only(update_record, {arg, "data_json"}))
        tools.append(
            ToolDefinition(
                name=name,
                effects=Effects.CHANGES,
                description=(f"Update a {res.text}'s fields via a JSON object: {res.update_fields}."),
                input_schema={
                    "type": "object",
                    "properties": {
                        arg: {"type": "string", "description": f"Planhat {res.text} _id"},
                        "data_json": {
                            "type": "string",
                            "description": f"JSON object with fields to update, e.g. {res.update_example}",
                        },
                    },
                    "required": [arg, "data_json"],
                },
                source="integration:planhat",
                priority=2,
            )
        )

    for res in _RESOURCES:
        if "list" in res.ops:
            make_list(res)
        if "get" in res.ops:
            make_get(res)
        if "create" in res.ops:
            make_create(res)
        if "update" in res.ops:
            make_update(res)

    # ── Tools that do not fit the table ───────────────────────────────────

    async def list_planhat_companies_lean(
        status: str = "", external_id: str = "", source_id: str = "", count: int = 500
    ) -> str:
        """Lightweight list of companies: Planhat ID, external ID, source ID, name."""
        params: dict[str, str] = {"limit": str(max(1, min(int(count), 5000)))}
        for key, value in (("status", status), ("externalId", external_id), ("sourceId", source_id)):
            if isinstance(value, str) and value.strip():
                params[key] = value.strip()
        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_BASE_URL}/leancompanies",
                _PROVIDER,
                "list lean companies",
                headers=headers,
                params=params,
            )
            if err:
                return err
            companies = resp.json()
        if not isinstance(companies, list):
            return "Error: unexpected Planhat answer to the lean company list."
        return format_entity_list(
            companies,
            lambda c: _fmt_record(c, _LEAN_COMPANY, detail=False),
            noun="company",
            plural="companies",
        )

    async def get_planhat_metrics(
        company_id: str,
        metric_id: str = "",
        from_date: str = "",
        to_date: str = "",
        count: int = 100,
    ) -> str:
        """Read the time-series values (usage, telemetry) of a company."""
        company, id_error = _validate_planhat_id(company_id, "company", _PH_COMPANY_HINT, "get_planhat_metrics")
        if id_error:
            return id_error
        params: dict[str, str] = {"cId": company, "limit": str(max(1, min(int(count), 5000)))}
        if isinstance(metric_id, str) and metric_id.strip():
            params["dimid"] = metric_id.strip()
        for key, raw, arg in (("from", from_date, "from_date"), ("to", to_date, "to_date")):
            if isinstance(raw, str) and raw.strip():
                days, err = _to_epoch_day(raw, arg)
                if err:
                    return err
                params[key] = str(days)
        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_BASE_URL}/dimensiondata",
                _PROVIDER,
                "get metrics",
                headers=headers,
                params=params,
            )
            if err:
                return err
            rows = resp.json()
        if not isinstance(rows, list):
            return "Error: unexpected Planhat answer to the metrics read."
        return format_entity_list(
            rows,
            lambda r: _fmt_record(r, _METRIC_LINE, detail=False),
            noun="metric value",
            empty_msg="No metric values found for this company and period.",
        )

    async def create_planhat_ticket(
        company_id: str,
        email: str,
        title: str,
        description: str = "",
        status: str = "",
        severity: str = "",
        source: str = "XTM One",
        source_id: str = "",
    ) -> str:
        """Create a support ticket through Planhat's ticket bulk upsert."""
        company, id_error = _validate_planhat_id(company_id, "company", _PH_COMPANY_HINT, "create_planhat_ticket")
        if id_error:
            return id_error
        if not isinstance(email, str) or not email.strip():
            return "Error: email is required to create a Planhat ticket (Planhat drops tickets without one)."
        if not isinstance(title, str) or not title.strip():
            return "Error: title is required to create a Planhat ticket."
        payload: dict[str, Any] = {
            "companyId": company,
            "email": email.strip(),
            "title": title.strip(),
            "source": source.strip() if isinstance(source, str) and source.strip() else "XTM One",
            # Planhat matches a ticket on its source id: a new one each time.
            "sourceId": (
                source_id.strip() if isinstance(source_id, str) and source_id.strip() else f"xtm-one-{uuid4().hex}"
            ),
        }
        for key, value in (("description", description), ("status", status), ("severity", severity)):
            if isinstance(value, str) and value.strip():
                payload[key] = value.strip()
        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "put",
                f"{_BASE_URL}/tickets",
                _PROVIDER,
                "create ticket",
                headers=headers,
                json=[payload],
            )
            if err:
                return err
            data = resp.json()
        result = _fmt_upsert_result(data, "ticket")
        if result.startswith("Error"):
            return result
        if isinstance(data, dict) and not data.get("created"):
            return f"Error: Planhat did not create the ticket. {result}"
        return f"Ticket '{payload['title']}' created for company {company}. {result}"

    async def update_planhat_ticket(ticket_id: str, data_json: str) -> str:
        """Update a ticket through Planhat's ticket bulk upsert, matched on its _id."""
        ticket, id_error = _validate_planhat_id(ticket_id, "ticket", "list_planhat_tickets", "update_planhat_ticket")
        if id_error:
            return id_error
        data, err = _load_json(data_json, "data_json", dict)
        if err:
            return err
        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "put",
                f"{_BASE_URL}/tickets",
                _PROVIDER,
                "update ticket",
                headers=headers,
                json=[{**data, "_id": ticket}],
            )
            if err:
                return err
            result = resp.json()
        text = _fmt_upsert_result(result, "ticket")
        if text.startswith("Error"):
            return text
        if isinstance(result, dict) and not result.get("updated"):
            return f"Ticket {ticket} was not changed (no matching ticket, or nothing to update). {text}"
        return f"Ticket {ticket} updated."

    async def bulk_upsert_planhat_records(model: str, records_json: str) -> str:
        """Create and/or update up to 5,000 records of one object in one call."""
        route = _BULK_MODELS.get(model.strip().lower()) if isinstance(model, str) else None
        if route is None:
            return f"Error: model must be one of {', '.join(sorted(_BULK_MODELS))}."
        records, err = _load_json(records_json, "records_json", list)
        if err:
            return err
        if not records or not all(isinstance(r, dict) for r in records):
            return "Error: records_json must be a non-empty JSON array of objects."
        if len(records) > _BULK_MAX_RECORDS:
            return f"Error: at most {_BULK_MAX_RECORDS} records per call, got {len(records)}."
        async with egress_client(timeout=120) as client:
            resp, err = await safe_request(
                client,
                "put",
                f"{_BASE_URL}/{route}",
                _PROVIDER,
                f"bulk upsert {model.strip().lower()} records",
                headers=headers,
                json=records,
            )
            if err:
                return err
            data = resp.json()
        return _fmt_upsert_result(data, model.strip().lower())

    async def delete_planhat_record(model: str, record_id: str) -> str:
        """Delete one record by object and ID."""
        route = _DELETE_MODELS.get(model.strip().lower()) if isinstance(model, str) else None
        if route is None:
            return f"Error: model must be one of {', '.join(sorted(_DELETE_MODELS))}."
        record, id_error = _validate_planhat_id(
            record_id,
            model.strip().lower().replace("_", " "),
            "the matching list_planhat_* tool",
            "delete_planhat_record",
        )
        if id_error:
            return id_error
        async with egress_client(timeout=30) as client:
            _, err = await safe_request(
                client,
                "delete",
                f"{_BASE_URL}/{route}/{_path_id(record)}",
                _PROVIDER,
                f"delete {model.strip().lower()}",
                headers=headers,
            )
            if err:
                return err
        return f"{model.strip().lower().replace('_', ' ').capitalize()} {record} deleted."

    executor.register("list_planhat_companies_lean", list_planhat_companies_lean)
    executor.register("get_planhat_metrics", get_planhat_metrics)
    executor.register("create_planhat_ticket", create_planhat_ticket)
    executor.register("update_planhat_ticket", update_planhat_ticket)
    executor.register("bulk_upsert_planhat_records", bulk_upsert_planhat_records)
    executor.register("delete_planhat_record", delete_planhat_record)

    models = sorted(_BULK_MODELS)
    tools += [
        ToolDefinition(
            name="list_planhat_companies_lean",
            effects=Effects.READ,
            description=(
                "Lightweight list of all companies: Planhat ID, External ID, Source ID "
                "(e.g. HubSpot) and name. Filter by status, externalId or sourceId. "
                "Use it to match IDs across systems."
            ),
            priority=2,
            input_schema={
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "description": "Company status, e.g. customer, prospect, lost",
                        "default": "",
                    },
                    "external_id": {"type": "string", "description": "Company externalId", "default": ""},
                    "source_id": {
                        "type": "string",
                        "description": "Company sourceId (e.g. the HubSpot id)",
                        "default": "",
                    },
                    "count": {
                        "type": "integer",
                        "default": 500,
                        "description": "Number of companies to return (max 5000)",
                    },
                },
                "required": [],
            },
            source="integration:planhat",
        ),
        ToolDefinition(
            name="get_planhat_metrics",
            effects=Effects.READ,
            description=(
                "Get time-series metric values (usage, telemetry) for a company: "
                "metric ID, date and value. Filter by metric and date range."
            ),
            priority=2,
            input_schema={
                "type": "object",
                "properties": {
                    "company_id": {"type": "string", "description": "Planhat company _id"},
                    "metric_id": {
                        "type": "string",
                        "description": "Metric (dimension) ID to filter by (optional)",
                        "default": "",
                    },
                    "from_date": {
                        "type": "string",
                        "description": "First day, YYYY-MM-DD (optional)",
                        "default": "",
                    },
                    "to_date": {
                        "type": "string",
                        "description": "Last day, YYYY-MM-DD (optional)",
                        "default": "",
                    },
                    "count": {
                        "type": "integer",
                        "default": 100,
                        "description": "Number of values to return (max 5000)",
                    },
                },
                "required": ["company_id"],
            },
            source="integration:planhat",
        ),
        ToolDefinition(
            name="create_planhat_ticket",
            effects=Effects.ADDS,
            description=(
                "Create a support ticket for a company: title, description, status, "
                "severity and the end user's email (Planhat drops a ticket without one)."
            ),
            priority=2,
            input_schema={
                "type": "object",
                "properties": {
                    "company_id": {"type": "string", "description": "Planhat company _id"},
                    "email": {"type": "string", "description": "Email of the end user who raised the ticket"},
                    "title": {"type": "string", "description": "Ticket title"},
                    "description": {"type": "string", "description": "Ticket description", "default": ""},
                    "status": {"type": "string", "description": "Ticket status, e.g. open", "default": ""},
                    "severity": {"type": "string", "description": "Ticket severity", "default": ""},
                    "source": {
                        "type": "string",
                        "description": "System the ticket comes from",
                        "default": "XTM One",
                    },
                    "source_id": {
                        "type": "string",
                        "description": "Ticket id in that system (generated when omitted)",
                        "default": "",
                    },
                },
                "required": ["company_id", "email", "title"],
            },
            source="integration:planhat",
        ),
        ToolDefinition(
            name="update_planhat_ticket",
            effects=Effects.CHANGES,
            description="Update a ticket's fields via a JSON object: status, title, description, severity, custom fields.",
            priority=2,
            input_schema={
                "type": "object",
                "properties": {
                    "ticket_id": {
                        "type": "string",
                        "description": "Planhat ticket _id (as returned by list_planhat_tickets)",
                    },
                    "data_json": {
                        "type": "string",
                        "description": 'JSON object with fields to update, e.g. {"status": "Closed"}',
                    },
                },
                "required": ["ticket_id", "data_json"],
            },
            source="integration:planhat",
        ),
        ToolDefinition(
            name="bulk_upsert_planhat_records",
            effects=Effects.ASKS,
            description=(
                "Create and/or update up to 5,000 records of one object in a single "
                "call. Each record is matched on _id, sourceId or externalId (an "
                "enduser also on email); an unmatched one is created. Returns what "
                "was created, updated and refused. Admin use: prefer the single-record "
                "tools."
            ),
            priority=2,
            input_schema={
                "type": "object",
                "properties": {
                    "model": {
                        "type": "string",
                        "enum": models,
                        "description": "Object the records belong to",
                    },
                    "records_json": {
                        "type": "string",
                        "description": (
                            'JSON array of records, e.g. [{"externalId": "ext-1", "stage": "Negotiation"}]'
                        ),
                    },
                },
                "required": ["model", "records_json"],
            },
            source="integration:planhat",
        ),
        ToolDefinition(
            name="delete_planhat_record",
            effects=Effects.DELETES,
            description=(
                "Delete one record by object and ID. Irreversible: confirm with the "
                "user which record before calling it."
            ),
            priority=2,
            input_schema={
                "type": "object",
                "properties": {
                    "model": {
                        "type": "string",
                        "enum": sorted(_DELETE_MODELS),
                        "description": "Object the record belongs to",
                    },
                    "record_id": {"type": "string", "description": "Planhat _id of the record"},
                },
                "required": ["model", "record_id"],
            },
            source="integration:planhat",
        ),
    ]
    return tools


_LEAN_COMPANY: tuple[_Show, ...] = (
    ("", "name", "t"),
    ("External ID", "externalId", "t"),
    ("Source ID", "sourceId", "t"),
)

_METRIC_LINE: tuple[_Show, ...] = (
    ("", "time", "d"),
    ("Metric", "dimensionId", "t"),
    ("Value", "value", "t"),
    ("Company", "companyName", "t"),
)


def _only(handler: Callable[..., Any], known: set[str]) -> Callable[..., Any]:
    """Drop the arguments a tool does not declare (a model sometimes invents one)."""

    async def call(**kwargs: Any) -> Any:
        return await handler(**{k: v for k, v in kwargs.items() if k in known})

    return call


# ── Tool builder ──────────────────────────────────────────────────────────


def build_tools(token: str, executor: CallableToolExecutor, **_kwargs: Any) -> list[ToolDefinition]:
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    # ── Company tools ─────────────────────────────────────────────────────

    async def list_planhat_companies(count: int = 20, sort: str = "-mrr") -> str | ToolResult:
        """List companies in Planhat with health, MRR, phase, and status.

        Planhat gives no total: a list as long as what was asked (or as the
        most one call returns) may have a rest, so it is partial. The data
        beside the text holds the fields of its lines; the sandbox workspace
        gets each company whole, as Planhat returns it.
        """
        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_BASE_URL}/companies",
                _PROVIDER,
                "list companies",
                headers=headers,
                params={"limit": str(count), "sort": sort},
            )
            if err:
                return err
            companies = resp.json() if resp is not None else None
        if not isinstance(companies, list):
            return "Error: unexpected Planhat answer to the company list."
        note = ""
        if len(companies) >= min(int(count), _COMPANIES_PER_CALL):
            note = f"The list stops at {len(companies):,} companies and Planhat gives no total, so more may exist: " + (
                "a call returns no more, read the other end with the opposite sort."
                if len(companies) >= _COMPANIES_PER_CALL
                else f"raise count (max {_COMPANIES_PER_CALL:,})."
            )
        return ToolResult(
            tool_call_id="",
            content=format_entity_list(companies, _fmt_company, noun="company"),
            structured=(
                companies
                if workspace_ingest_requested()
                else [{key: c.get(key) for key in _COMPANY_LINE_FIELDS} for c in companies]
            ),
            partial=bool(note),
            structured_note=note,
        )

    async def get_planhat_company(company_id: str) -> str:
        """Get detailed information about a specific company by ID."""
        normalized_company_id, id_error = _validate_planhat_id(
            company_id,
            "company",
            "list_planhat_companies or search_planhat_companies",
            "get_planhat_company",
        )
        if id_error:
            return id_error

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_BASE_URL}/companies/{normalized_company_id}",
                _PROVIDER,
                "get company",
                headers=headers,
            )
            if err:
                return err
            return _fmt_company_detail(resp.json())

    async def search_planhat_companies(query: str, count: int = 15, **_kwargs: Any) -> str:
        """Search companies by name. Uses the lean list endpoint for efficient lookup."""
        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_BASE_URL}/leancompanies",
                _PROVIDER,
                "search companies",
                headers=headers,
                params={"limit": "500", "select": "_id,name,h,mrr,phase,status"},
            )
            if err:
                return err
            companies = resp.json()
            q = query.lower()
            matches = [c for c in companies if q in (c.get("name") or "").lower()]
            return format_entity_list(
                matches[:count],
                _fmt_company,
                noun="company",
                total=len(matches),
                empty_msg=f"No companies matching '{query}'.",
            )

    async def create_planhat_company(
        name: str,
        status: str = "prospect",
        phase: str = "",
        description: str = "",
        external_id: str = "",
    ) -> str:
        """Create a new company in Planhat."""
        payload: dict[str, Any] = {"name": name, "status": status}
        if phase:
            payload["phase"] = phase
        if description:
            payload["description"] = description
        if external_id:
            payload["externalId"] = external_id
        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "post",
                f"{_BASE_URL}/companies",
                _PROVIDER,
                "create company",
                headers=headers,
                json=payload,
            )
            if err:
                return err
            data = resp.json()
            return f"Company '{name}' created. ID: {data.get('_id', '')}"

    async def update_planhat_company(company_id: str, data_json: str) -> str:
        """Update a company's fields (name, phase, status, tags, custom, etc.) via JSON."""
        try:
            data = json.loads(data_json)
        except ValueError:
            return "Error: data_json must be valid JSON."
        async with egress_client(timeout=30) as client:
            _, err = await safe_request(
                client,
                "put",
                f"{_BASE_URL}/companies/{company_id}",
                _PROVIDER,
                "update company",
                headers=headers,
                json=data,
            )
            if err:
                return err
            return f"Company {company_id} updated."

    # ── Enduser tools ─────────────────────────────────────────────────────

    async def list_planhat_endusers(company_id: str = "", count: int = 20) -> str:
        """List end users (contacts). Optionally filter by company ID."""
        params: dict[str, str] = {"limit": str(count)}
        if company_id:
            params["companyId"] = company_id
        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_BASE_URL}/endusers",
                _PROVIDER,
                "list endusers",
                headers=headers,
                params=params,
            )
            if err:
                return err
            return format_entity_list(resp.json(), _fmt_enduser, noun="enduser")

    async def get_planhat_enduser(enduser_id: str) -> str:
        """Get detailed information about a specific enduser by ID."""
        normalized_enduser_id, id_error = _validate_planhat_id(
            enduser_id,
            "enduser",
            "list_planhat_endusers",
            "get_planhat_enduser",
        )
        if id_error:
            return id_error

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_BASE_URL}/endusers/{normalized_enduser_id}",
                _PROVIDER,
                "get enduser",
                headers=headers,
            )
            if err:
                return err
            return _fmt_enduser_detail(resp.json())

    async def create_planhat_enduser(
        email: str,
        company_id: str,
        first_name: str = "",
        last_name: str = "",
        position: str = "",
        phone: str = "",
    ) -> str:
        """Create an enduser (contact) in Planhat. Requires email and companyId."""
        payload: dict[str, Any] = {"email": email, "companyId": company_id}
        if first_name:
            payload["firstName"] = first_name
        if last_name:
            payload["lastName"] = last_name
        if position:
            payload["position"] = position
        if phone:
            payload["phone"] = phone
        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "post",
                f"{_BASE_URL}/endusers",
                _PROVIDER,
                "create enduser",
                headers=headers,
                json=payload,
            )
            if err:
                return err
            data = resp.json()
            return f"Enduser '{data.get('name', email)}' created. ID: {data.get('_id', '')}"

    async def update_planhat_enduser(enduser_id: str, data_json: str) -> str:
        """Update an enduser's fields (name, position, tags, custom, etc.) via JSON."""
        try:
            data = json.loads(data_json)
        except ValueError:
            return "Error: data_json must be valid JSON."
        async with egress_client(timeout=30) as client:
            _, err = await safe_request(
                client,
                "put",
                f"{_BASE_URL}/endusers/{enduser_id}",
                _PROVIDER,
                "update enduser",
                headers=headers,
                json=data,
            )
            if err:
                return err
            return f"Enduser {enduser_id} updated."

    # ── Conversation/Note tools ───────────────────────────────────────────

    async def list_planhat_conversations(company_id: str = "", count: int = 15) -> str:
        """List conversations (notes, emails, calls, tickets) optionally filtered by company."""
        params: dict[str, str] = {"limit": str(count), "sort": "-date"}
        if company_id:
            params["companyId"] = company_id
        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_BASE_URL}/conversations",
                _PROVIDER,
                "list conversations",
                headers=headers,
                params=params,
            )
            if err:
                return err
            return format_entity_list(resp.json(), _fmt_conversation, noun="conversation")

    async def create_planhat_note(company_id: str, description: str, subject: str = "", note_type: str = "note") -> str:
        """Create a conversation/note for a company. Type can be 'note' or a custom touch type."""
        payload: dict[str, Any] = {
            "companyId": company_id,
            "description": description,
            "type": note_type,
        }
        if subject:
            payload["subject"] = subject
        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "post",
                f"{_BASE_URL}/conversations",
                _PROVIDER,
                "create note",
                headers=headers,
                json=payload,
            )
            if err:
                return err
            data = resp.json()
            return f"Note created for company {company_id}. ID: {data.get('_id', '')}"

    # ── Task tools ────────────────────────────────────────────────────────

    async def list_planhat_tasks(company_id: str = "", count: int = 20) -> str:
        """List tasks. Optionally filter by company ID.

        For a full cross-company survey in a single call use
        ``list_all_planhat_tasks`` instead — iterating per company exhausts
        the tool-call budget on large workspaces.
        """
        params: dict[str, str] = {"limit": str(count), "sort": "-startTime"}
        if company_id:
            params["companyId"] = company_id
        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_BASE_URL}/tasks",
                _PROVIDER,
                "list tasks",
                headers=headers,
                params=params,
            )
            if err:
                return err
            return format_entity_list(resp.json(), _fmt_task, noun="task")

    async def list_all_planhat_tasks(include_done: bool = False, count: int = 500) -> str:
        """Fetch ALL Planhat tasks across all companies in a single call.

        Use this instead of calling ``list_planhat_tasks`` per company — that
        requires O(N companies) tool calls and exhausts the iteration budget
        in bulk-fetch assignments.  A single call returns tasks from
        the entire Planhat workspace, grouped by company name.

        ``include_done``  – when False (default) archived tasks are filtered
                            out client-side (the /tasks endpoint has no
                            archived-status filter); pass True to include them.
        ``count``         – maximum tasks fetched from the API (default 500,
                            max 2000).  The limit applies BEFORE the archived
                            filter, so fewer open tasks may be returned.
        """
        count = max(1, min(count, 2000))
        params: dict[str, str] = {"limit": str(count), "sort": "-startTime"}
        async with egress_client(timeout=60) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_BASE_URL}/tasks",
                _PROVIDER,
                "list all tasks",
                headers=headers,
                params=params,
            )
            if err:
                return err
            # Parse inside the client context, matching every other tool in
            # this module — relying on httpx's eager body buffering to read
            # after close would break if safe_request ever streamed responses.
            tasks = resp.json()
        if not isinstance(tasks, list):
            tasks = []
        fetched = len(tasks)
        # The API limit is applied before the client-side archived filter, so
        # hitting it means older tasks (including open ones) were cut off.
        truncation = (
            f"\n\n[Note: only the {fetched} most recent tasks were fetched "
            "(count limit reached); older tasks may exist — raise count "
            "(max 2000) for a fuller survey.]"
            if fetched >= count
            else ""
        )
        if not include_done:
            tasks = [t for t in tasks if not t.get("isArchived")]
        if not tasks:
            empty = "No open tasks found." if not include_done else "No tasks found."
            return empty + truncation

        # Group by company name for readability.
        by_company: dict[str, list[dict]] = {}
        for t in tasks:
            company = t.get("companyName") or t.get("companyId") or "Unknown"
            by_company.setdefault(company, []).append(t)

        sections: list[str] = []
        for company, ctasks in sorted(by_company.items()):
            header = f"{company} ({len(ctasks)} task{'s' if len(ctasks) != 1 else ''}):"
            # Re-inject the resolved company label so _fmt_task never renders
            # "Company: ?" for tasks that only carry a companyId.
            body = "\n".join(f"  {_fmt_task({**t, 'companyName': company})}" for t in ctasks)
            sections.append(f"{header}\n{body}")

        label = "open" if not include_done else "total"
        summary = (
            f"Found {len(tasks)} {label} task{'s' if len(tasks) != 1 else ''} "
            f"across {len(by_company)} "
            f"{'company' if len(by_company) == 1 else 'companies'}:"
        )
        return summary + "\n\n" + "\n\n".join(sections) + truncation

    async def create_planhat_task(
        company_id: str,
        action: str,
        description: str = "",
        start_time: str = "",
        status: str = "In-progress",
    ) -> str:
        """Create a task for a company. 'action' is the task title (e.g. 'Send Invoice')."""
        payload: dict[str, Any] = {
            "companyId": company_id,
            "mainType": "task",
            "action": action,
            "status": status,
        }
        if description:
            payload["description"] = description
        if start_time:
            payload["startTime"] = start_time
        else:
            payload["noSpecificTime"] = True
        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "post",
                f"{_BASE_URL}/tasks",
                _PROVIDER,
                "create task",
                headers=headers,
                json=payload,
            )
            if err:
                return err
            data = resp.json()
            return f"Task '{action}' created for company {company_id}. ID: {data.get('_id', '')}"

    async def update_planhat_task(task_id: str, data_json: str) -> str:
        """Update a task's fields (action, status, isArchived, description, etc.) via JSON.

        To mark a task as done, set {"isArchived": true}."""
        try:
            data = json.loads(data_json)
        except ValueError:
            return "Error: data_json must be valid JSON."
        async with egress_client(timeout=30) as client:
            _, err = await safe_request(
                client,
                "put",
                f"{_BASE_URL}/tasks/{task_id}",
                _PROVIDER,
                "update task",
                headers=headers,
                json=data,
            )
            if err:
                return err
            return f"Task {task_id} updated."

    # ── Opportunity tools ─────────────────────────────────────────────────

    async def list_planhat_opportunities(company_id: str = "", count: int = 15) -> str:
        """List sales opportunities with title, stage, status, and revenue."""
        params: dict[str, str] = {"limit": str(count)}
        if company_id:
            params["companyId"] = company_id
        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_BASE_URL}/opportunities",
                _PROVIDER,
                "list opportunities",
                headers=headers,
                params=params,
            )
            if err:
                return err
            return format_entity_list(resp.json(), _fmt_opportunity, noun="opportunity")

    async def create_planhat_opportunity(
        company_id: str,
        title: str,
        sales_stage: str = "",
        mrr: float = 0,
        nrr: float = 0,
        status: str = "active",
    ) -> str:
        """Create a sales opportunity for a company."""
        payload: dict[str, Any] = {
            "companyId": company_id,
            "title": title,
            "status": status,
        }
        if sales_stage:
            payload["salesStage"] = sales_stage
        if mrr:
            payload["mrr"] = mrr
        if nrr:
            payload["nrr"] = nrr
        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "post",
                f"{_BASE_URL}/opportunities",
                _PROVIDER,
                "create opportunity",
                headers=headers,
                json=payload,
            )
            if err:
                return err
            data = resp.json()
            return f"Opportunity '{title}' created. ID: {data.get('_id', '')}"

    async def update_planhat_opportunity(opportunity_id: str, data_json: str) -> str:
        """Update an opportunity's fields (salesStage, status, mrr, title, etc.) via JSON.

        Status can be: 'active', 'won', or 'lost'."""
        try:
            data = json.loads(data_json)
        except ValueError:
            return "Error: data_json must be valid JSON."
        async with egress_client(timeout=30) as client:
            _, err = await safe_request(
                client,
                "put",
                f"{_BASE_URL}/opportunities/{opportunity_id}",
                _PROVIDER,
                "update opportunity",
                headers=headers,
                json=data,
            )
            if err:
                return err
            return f"Opportunity {opportunity_id} updated."

    # ── License tools ─────────────────────────────────────────────────────

    async def list_planhat_licenses(company_id: str = "", count: int = 20) -> str:
        """List licenses (subscriptions) with MRR, renewal status, and dates."""
        params: dict[str, str] = {"limit": str(count)}
        if company_id:
            params["companyId"] = company_id
        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_BASE_URL}/licenses",
                _PROVIDER,
                "list licenses",
                headers=headers,
                params=params,
            )
            if err:
                return err
            return format_entity_list(resp.json(), _fmt_license, noun="license")

    # ── Asset tools ───────────────────────────────────────────────────────

    async def list_planhat_assets(company_id: str = "", count: int = 20) -> str:
        """List assets (product instances, subscriptions). Optionally filter by company."""
        params: dict[str, str] = {"limit": str(count)}
        if company_id:
            params["companyId"] = company_id
        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_BASE_URL}/assets",
                _PROVIDER,
                "list assets",
                headers=headers,
                params=params,
            )
            if err:
                return err
            return format_entity_list(resp.json(), _fmt_asset, noun="asset")

    # ── Ticket tools ──────────────────────────────────────────────────────

    async def list_planhat_tickets(company_id: str = "", status: str = "", count: int = 20) -> str:
        """List support tickets. Optionally filter by company and/or status.

        The /tickets endpoint ignores a ``status`` query parameter, so the
        filter runs here on a wider page and ``count`` applies after it.
        """
        wanted = status.strip().lower() if isinstance(status, str) else ""
        page = min(max(count * 10, 200), 2000) if wanted else count
        params: dict[str, str] = {"limit": str(page)}
        if company_id:
            params["companyId"] = company_id
        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_BASE_URL}/tickets",
                _PROVIDER,
                "list tickets",
                headers=headers,
                params=params,
            )
            if err:
                return err
            tickets = resp.json()
            if wanted and isinstance(tickets, list):
                tickets = [t for t in tickets if isinstance(t, dict) and _ticket_matches_status(t, wanted)][:count]
            return format_entity_list(tickets, _fmt_ticket, noun="ticket")

    async def get_planhat_ticket(ticket_id: str) -> str:
        """Get a single support ticket by its ID.

        Planhat stores tickets as conversations of type "ticket", and the
        dedicated /tickets endpoint only supports listing and deleting — there
        is no /tickets/{id} read route. A single ticket is therefore retrieved
        via the conversations endpoint using the same _id that
        list_planhat_tickets returns.
        """
        normalized_ticket_id, id_error = _validate_planhat_id(
            ticket_id,
            "ticket",
            "list_planhat_tickets",
            "get_planhat_ticket",
        )
        if id_error:
            return id_error

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_BASE_URL}/conversations/{normalized_ticket_id}",
                _PROVIDER,
                "get ticket",
                headers=headers,
            )
            if err:
                return err
            return _fmt_ticket_detail(resp.json())

    async def get_planhat_conversation(conversation_id: str) -> str:
        """Get one conversation by its ID: full body and send time (UTC)."""
        normalized_id, id_error = _validate_planhat_id(
            conversation_id,
            "conversation",
            "list_planhat_conversations",
            "get_planhat_conversation",
        )
        if id_error:
            return id_error

        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{_BASE_URL}/conversations/{normalized_id}",
                _PROVIDER,
                "get conversation",
                headers=headers,
            )
            if err:
                return err
            return _fmt_conversation_detail(resp.json())

    # ── Register all tools ────────────────────────────────────────────────

    executor.register("list_planhat_companies", list_planhat_companies)
    executor.register("get_planhat_company", get_planhat_company)
    executor.register("search_planhat_companies", search_planhat_companies)
    executor.register("create_planhat_company", create_planhat_company)
    executor.register("update_planhat_company", update_planhat_company)
    executor.register("list_planhat_endusers", list_planhat_endusers)
    executor.register("get_planhat_enduser", get_planhat_enduser)
    executor.register("create_planhat_enduser", create_planhat_enduser)
    executor.register("update_planhat_enduser", update_planhat_enduser)
    executor.register("list_planhat_conversations", list_planhat_conversations)
    executor.register("create_planhat_note", create_planhat_note)
    executor.register("list_planhat_tasks", list_planhat_tasks)
    executor.register("list_all_planhat_tasks", list_all_planhat_tasks)
    executor.register("create_planhat_task", create_planhat_task)
    executor.register("update_planhat_task", update_planhat_task)
    executor.register("list_planhat_opportunities", list_planhat_opportunities)
    executor.register("create_planhat_opportunity", create_planhat_opportunity)
    executor.register("update_planhat_opportunity", update_planhat_opportunity)
    executor.register("list_planhat_licenses", list_planhat_licenses)
    executor.register("list_planhat_assets", list_planhat_assets)
    executor.register("list_planhat_tickets", list_planhat_tickets)
    executor.register("get_planhat_ticket", get_planhat_ticket)
    executor.register("get_planhat_conversation", get_planhat_conversation)

    base_tools = [
        # ── Company (5) ──────────────────────────────────────────────────
        ToolDefinition(
            name="list_planhat_companies",
            effects=Effects.READ,
            answers_data=True,
            workspace_ingest=True,
            description="List companies in Planhat with health score (0-100), CSM score, MRR, phase, and status.",
            priority=0,
            input_schema={
                "type": "object",
                "properties": {
                    "count": {
                        "type": "integer",
                        "default": 20,
                        "description": "Number of companies to return (max 2000)",
                    },
                    "sort": {
                        "type": "string",
                        "default": "-mrr",
                        "description": "Sort field. Prefix with - for descending. Common: -mrr, -h, name, -lastActive",
                    },
                },
                "required": [],
            },
            source="integration:planhat",
        ),
        ToolDefinition(
            name="get_planhat_company",
            effects=Effects.READ,
            description="Get detailed info about a specific Planhat company including health, MRR, ARR, renewal date, owner, tags, and custom fields.",
            priority=0,
            input_schema={
                "type": "object",
                "properties": {
                    "company_id": {
                        "type": "string",
                        "description": "Planhat company _id",
                    }
                },
                "required": ["company_id"],
            },
            source="integration:planhat",
        ),
        ToolDefinition(
            name="search_planhat_companies",
            effects=Effects.READ,
            description="Search companies by name in Planhat.",
            priority=0,
            input_schema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Search text (case-insensitive name match)",
                    },
                    "count": {
                        "type": "integer",
                        "default": 15,
                        "description": "Max results to return",
                    },
                },
                "required": ["query"],
            },
            source="integration:planhat",
        ),
        ToolDefinition(
            name="create_planhat_company",
            effects=Effects.ADDS,
            description="Create a new company in Planhat.",
            input_schema={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Company name (required)",
                    },
                    "status": {
                        "type": "string",
                        "enum": ["prospect", "coming", "customer", "canceled", "lost"],
                        "default": "prospect",
                    },
                    "phase": {
                        "type": "string",
                        "description": "Lifecycle phase (must match a phase in Planhat)",
                        "default": "",
                    },
                    "description": {
                        "type": "string",
                        "description": "Company description",
                        "default": "",
                    },
                    "external_id": {
                        "type": "string",
                        "description": "External system ID",
                        "default": "",
                    },
                },
                "required": ["name"],
            },
            source="integration:planhat",
            priority=1,
        ),
        ToolDefinition(
            name="update_planhat_company",
            effects=Effects.CHANGES,
            description="Update a company's fields (name, phase, status, tags, custom fields, etc.) via a JSON object.",
            input_schema={
                "type": "object",
                "properties": {
                    "company_id": {
                        "type": "string",
                        "description": "Planhat company _id",
                    },
                    "data_json": {
                        "type": "string",
                        "description": 'JSON object with fields to update, e.g. {"phase": "Onboarding", "tags": ["enterprise"]}',
                    },
                },
                "required": ["company_id", "data_json"],
            },
            source="integration:planhat",
            priority=1,
        ),
        # ── Enduser (4) ─────────────────────────────────────────────────
        ToolDefinition(
            name="list_planhat_endusers",
            effects=Effects.READ,
            description="List end users (contacts) with name, email, position, and NPS. Optionally filter by company.",
            priority=0,
            input_schema={
                "type": "object",
                "properties": {
                    "company_id": {
                        "type": "string",
                        "description": "Company ID to filter by (optional)",
                        "default": "",
                    },
                    "count": {
                        "type": "integer",
                        "default": 20,
                        "description": "Number of endusers to return (max 2000)",
                    },
                },
                "required": [],
            },
            source="integration:planhat",
        ),
        ToolDefinition(
            name="get_planhat_enduser",
            effects=Effects.READ,
            description="Get detailed info about a specific enduser (contact) including NPS, tags, custom fields.",
            input_schema={
                "type": "object",
                "properties": {
                    "enduser_id": {
                        "type": "string",
                        "description": "Planhat enduser _id",
                    }
                },
                "required": ["enduser_id"],
            },
            source="integration:planhat",
            priority=1,
        ),
        ToolDefinition(
            name="create_planhat_enduser",
            effects=Effects.ADDS,
            description="Create an enduser (contact) in Planhat. Requires email and company ID.",
            input_schema={
                "type": "object",
                "properties": {
                    "email": {
                        "type": "string",
                        "description": "Email address (required)",
                    },
                    "company_id": {
                        "type": "string",
                        "description": "Planhat company ID (required)",
                    },
                    "first_name": {
                        "type": "string",
                        "description": "First name",
                        "default": "",
                    },
                    "last_name": {
                        "type": "string",
                        "description": "Last name",
                        "default": "",
                    },
                    "position": {
                        "type": "string",
                        "description": "Role/position, e.g. 'CFO'",
                        "default": "",
                    },
                    "phone": {
                        "type": "string",
                        "description": "Phone number",
                        "default": "",
                    },
                },
                "required": ["email", "company_id"],
            },
            source="integration:planhat",
            priority=1,
        ),
        ToolDefinition(
            name="update_planhat_enduser",
            effects=Effects.CHANGES,
            description="Update an enduser's fields (name, position, tags, phone, custom, etc.) via a JSON object.",
            input_schema={
                "type": "object",
                "properties": {
                    "enduser_id": {
                        "type": "string",
                        "description": "Planhat enduser _id",
                    },
                    "data_json": {
                        "type": "string",
                        "description": "JSON object with fields to update",
                    },
                },
                "required": ["enduser_id", "data_json"],
            },
            source="integration:planhat",
            priority=1,
        ),
        # ── Conversations / Notes (2) ────────────────────────────────────
        ToolDefinition(
            name="list_planhat_conversations",
            effects=Effects.READ,
            description=(
                "List conversations (notes, emails, calls, tickets) sorted by date, "
                "each with its send time (UTC) and a 200-character preview. "
                "Optionally filter by company. Read one in full with "
                "get_planhat_conversation."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "company_id": {
                        "type": "string",
                        "description": "Company ID to filter by (optional)",
                        "default": "",
                    },
                    "count": {
                        "type": "integer",
                        "default": 15,
                        "description": "Number of conversations to return (max 2000)",
                    },
                },
                "required": [],
            },
            source="integration:planhat",
            priority=1,
        ),
        ToolDefinition(
            name="create_planhat_note",
            effects=Effects.ADDS,
            description="Create a conversation/note for a Planhat company. Type defaults to 'note' but can be a custom touch type.",
            priority=0,
            input_schema={
                "type": "object",
                "properties": {
                    "company_id": {
                        "type": "string",
                        "description": "Company ID (required)",
                    },
                    "description": {
                        "type": "string",
                        "description": "Note content/body (required)",
                    },
                    "subject": {
                        "type": "string",
                        "description": "Note subject/title",
                        "default": "",
                    },
                    "note_type": {
                        "type": "string",
                        "description": "Conversation type: 'note' or a custom touch type name",
                        "default": "note",
                    },
                },
                "required": ["company_id", "description"],
            },
            source="integration:planhat",
        ),
        # ── Tasks (4) ───────────────────────────────────────────────────
        ToolDefinition(
            name="list_planhat_tasks",
            effects=Effects.READ,
            description=(
                "List tasks with title, status, and due date. Optionally filter by company. "
                "For a full cross-company survey in a single call use "
                "``list_all_planhat_tasks`` instead."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "company_id": {
                        "type": "string",
                        "description": "Company ID to filter by (optional)",
                        "default": "",
                    },
                    "count": {
                        "type": "integer",
                        "default": 20,
                        "description": "Number of tasks to return (max 10000)",
                    },
                },
                "required": [],
            },
            source="integration:planhat",
            priority=1,
        ),
        ToolDefinition(
            name="list_all_planhat_tasks",
            effects=Effects.READ,
            description=(
                "Fetch ALL Planhat tasks across all companies in a single call. "
                "Use this instead of calling list_planhat_tasks per company — "
                "iterating per company exhausts the tool-call budget on large workspaces. "
                "Results are grouped by company name. "
                "Pass include_done=true to include archived/completed tasks."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "include_done": {
                        "type": "boolean",
                        "default": False,
                        "description": "Include archived/done tasks (default: false = open tasks only)",
                    },
                    "count": {
                        "type": "integer",
                        "default": 500,
                        "description": (
                            "Maximum tasks fetched from the API (default 500, "
                            "max 2000). Applied before the open-task filter, "
                            "so fewer open tasks may be returned."
                        ),
                    },
                },
                "required": [],
            },
            source="integration:planhat",
            priority=1,
        ),
        ToolDefinition(
            name="create_planhat_task",
            effects=Effects.ADDS,
            description="Create a task for a Planhat company. The 'action' field is the task title.",
            input_schema={
                "type": "object",
                "properties": {
                    "company_id": {
                        "type": "string",
                        "description": "Company ID (required)",
                    },
                    "action": {
                        "type": "string",
                        "description": "Task title, e.g. 'Send Invoice', 'Schedule QBR' (required)",
                    },
                    "description": {
                        "type": "string",
                        "description": "Task description/details",
                        "default": "",
                    },
                    "start_time": {
                        "type": "string",
                        "description": "Due date/time in ISO format (optional)",
                        "default": "",
                    },
                    "status": {
                        "type": "string",
                        "description": "Task status, e.g. 'In-progress', 'Done'",
                        "default": "In-progress",
                    },
                },
                "required": ["company_id", "action"],
            },
            source="integration:planhat",
            priority=1,
        ),
        ToolDefinition(
            name="update_planhat_task",
            effects=Effects.CHANGES,
            description='Update a task\'s fields via JSON. Set {"isArchived": true} to mark done. Fields: action, description, status, startTime, isArchived.',
            input_schema={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "description": "Planhat task _id"},
                    "data_json": {
                        "type": "string",
                        "description": 'JSON object with fields to update, e.g. {"isArchived": true}',
                    },
                },
                "required": ["task_id", "data_json"],
            },
            source="integration:planhat",
            priority=1,
        ),
        # ── Opportunities (3) ───────────────────────────────────────────
        ToolDefinition(
            name="list_planhat_opportunities",
            effects=Effects.READ,
            description="List sales opportunities with title, stage, status, and revenue (MRR/ARR).",
            input_schema={
                "type": "object",
                "properties": {
                    "company_id": {
                        "type": "string",
                        "description": "Company ID to filter by (optional)",
                        "default": "",
                    },
                    "count": {
                        "type": "integer",
                        "default": 15,
                        "description": "Number of opportunities to return (max 2000)",
                    },
                },
                "required": [],
            },
            source="integration:planhat",
            priority=1,
        ),
        ToolDefinition(
            name="create_planhat_opportunity",
            effects=Effects.ADDS,
            description="Create a sales opportunity for a company with title, stage, and revenue values.",
            input_schema={
                "type": "object",
                "properties": {
                    "company_id": {
                        "type": "string",
                        "description": "Company ID (required)",
                    },
                    "title": {
                        "type": "string",
                        "description": "Opportunity title (required)",
                    },
                    "sales_stage": {
                        "type": "string",
                        "description": "Sales stage, e.g. 'Pitched', 'Negotiation'",
                        "default": "",
                    },
                    "mrr": {
                        "type": "number",
                        "description": "Monthly recurring revenue value",
                        "default": 0,
                    },
                    "nrr": {
                        "type": "number",
                        "description": "Non-recurring revenue value",
                        "default": 0,
                    },
                    "status": {
                        "type": "string",
                        "enum": ["active", "won", "lost"],
                        "default": "active",
                    },
                },
                "required": ["company_id", "title"],
            },
            source="integration:planhat",
            priority=1,
        ),
        ToolDefinition(
            name="update_planhat_opportunity",
            effects=Effects.CHANGES,
            description="Update an opportunity's fields via JSON. Fields: title, salesStage, status (active/won/lost), mrr, arr, nrr, closeDate.",
            input_schema={
                "type": "object",
                "properties": {
                    "opportunity_id": {
                        "type": "string",
                        "description": "Planhat opportunity _id",
                    },
                    "data_json": {
                        "type": "string",
                        "description": 'JSON object with fields to update, e.g. {"status": "won", "salesStage": "Closed won"}',
                    },
                },
                "required": ["opportunity_id", "data_json"],
            },
            source="integration:planhat",
            priority=1,
        ),
        # ── Licenses (1) ────────────────────────────────────────────────
        ToolDefinition(
            name="list_planhat_licenses",
            effects=Effects.READ,
            description="List licenses (subscriptions) with MRR, product, renewal status, and dates. Optionally filter by company.",
            priority=2,
            input_schema={
                "type": "object",
                "properties": {
                    "company_id": {
                        "type": "string",
                        "description": "Company ID to filter by (optional)",
                        "default": "",
                    },
                    "count": {
                        "type": "integer",
                        "default": 20,
                        "description": "Number of licenses to return (max 2000)",
                    },
                },
                "required": [],
            },
            source="integration:planhat",
        ),
        # ── Assets (1) ──────────────────────────────────────────────────
        ToolDefinition(
            name="list_planhat_assets",
            effects=Effects.READ,
            description="List assets (product instances) with name, value, and status. Optionally filter by company.",
            priority=2,
            input_schema={
                "type": "object",
                "properties": {
                    "company_id": {
                        "type": "string",
                        "description": "Company ID to filter by (optional)",
                        "default": "",
                    },
                    "count": {
                        "type": "integer",
                        "default": 20,
                        "description": "Number of assets to return (max 2000)",
                    },
                },
                "required": [],
            },
            source="integration:planhat",
        ),
        # ── Tickets and one conversation read (3) ─────────────────────
        ToolDefinition(
            name="list_planhat_tickets",
            effects=Effects.READ,
            description=(
                "List support tickets with status, subject, source, and severity. "
                "Filter by company and/or status: 'open' = any status other than "
                "Closed, Solved or Resolved; 'closed' = those; any other value "
                "(e.g. 'Queued', 'In Progress', 'Waiting for customer') matches "
                "the status exactly, case-insensitive. count applies after the filter."
            ),
            priority=2,
            input_schema={
                "type": "object",
                "properties": {
                    "company_id": {
                        "type": "string",
                        "description": "Company ID to filter by (optional)",
                        "default": "",
                    },
                    "status": {
                        "type": "string",
                        "description": "Filter by ticket status: 'open', 'closed', or an exact status such as 'Queued'",
                        "default": "",
                    },
                    "count": {
                        "type": "integer",
                        "default": 20,
                        "description": "Number of tickets to return (max 10000)",
                    },
                },
                "required": [],
            },
            source="integration:planhat",
        ),
        ToolDefinition(
            name="get_planhat_ticket",
            effects=Effects.READ,
            description=(
                "Get full details of a single support ticket by its ID "
                "(the _id returned by list_planhat_tickets), including status, "
                "source, severity, content, company, custom fields, creation "
                "date and last update (updatedAt; Planhat exposes no status "
                "history)."
            ),
            priority=1,
            input_schema={
                "type": "object",
                "properties": {
                    "ticket_id": {
                        "type": "string",
                        "description": "Planhat ticket _id (as returned by list_planhat_tickets)",
                    }
                },
                "required": ["ticket_id"],
            },
            source="integration:planhat",
        ),
        ToolDefinition(
            name="get_planhat_conversation",
            effects=Effects.READ,
            description=(
                "Get one conversation (note, email, call, ticket) by its ID (the "
                "_id returned by list_planhat_conversations): the full body, "
                "subject, type, send time (UTC), company and users."
            ),
            priority=1,
            input_schema={
                "type": "object",
                "properties": {
                    "conversation_id": {
                        "type": "string",
                        "description": "Planhat conversation _id (as returned by list_planhat_conversations)",
                    }
                },
                "required": ["conversation_id"],
            },
            source="integration:planhat",
        ),
    ]
    return base_tools + _build_record_tools(headers, executor)
