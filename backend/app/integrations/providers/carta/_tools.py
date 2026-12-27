# SPDX-License-Identifier: Apache-2.0

"""The Carta tools: a curated table of the Issuer API, one tool per operation.

Reads cover what a finance, legal or people agent needs about the company's
equity: the issuers the app reaches, the issuer profile, the cap table and the
stakeholder cap table, share classes, stakeholders and their equity summary,
certificates, option grants, RSUs, RSAs, warrants, convertible notes, SARs,
PIUs, phantoms, fair market values (409A), option exercises, transactions,
interests, vesting templates and points of contact. Lists page with
``page_size`` / ``page_token``. Holder-level reads name the people they
return in their description: they are people data.

Writes are only those Carta's Issuer API documents: a draft option grant (it
stays a draft until approved in Carta). Each is named with a write verb so a
read-only binding withholds it, and asks a person on every call.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects, ToolEffects, effects_of_method

from ._client import PROVIDER, SOURCE, CartaClient, seg

#: The longest text a tool answers; the rest is cut with a note.
MAX_ANSWER_CHARS = 24_000
REDACTED = "[redacted]"
#: A tool description's people-data label.
PEOPLE_DATA = " People data: it names individual holders; share it only with those entitled to it."

#: Keys whose value is never answered.
_SECRET_KEYS = frozenset({"token", "accesstoken", "clientsecret", "secret", "password", "taxid", "ssn"})
#: Keys whose value is masked to its last four characters.
_MASKED_KEYS = frozenset({"accountnumber", "bankaccountnumber", "iban", "routingnumber"})


def _norm(key: Any) -> str:
    return str(key).replace("_", "").replace("-", "").lower()


def _mask(value: Any) -> Any:
    if not isinstance(value, (str, int)):
        return value
    text = str(value).replace(" ", "")
    return "****" if len(text) <= 4 else f"****{text[-4:]}"


def sanitize(data: Any) -> Any:
    """*data* with every secret or tax id redacted and bank numbers masked."""
    if isinstance(data, dict):
        out: dict[str, Any] = {}
        for key, value in data.items():
            norm = _norm(key)
            if norm in _SECRET_KEYS:
                out[key] = REDACTED
            elif norm in _MASKED_KEYS:
                out[key] = _mask(value)
            else:
                out[key] = sanitize(value)
        return out
    if isinstance(data, list):
        return [sanitize(item) for item in data]
    return data


def _page_note(data: Any) -> str:
    if isinstance(data, dict) and data.get("nextPageToken"):
        return f" (more: pass page_token={data['nextPageToken']})"
    return ""


def render(title: str, data: Any) -> str:
    """A tool answer: a title line, then the sanitized data as compact JSON, bounded."""
    if data is None:
        return title
    body = json.dumps(sanitize(data), ensure_ascii=False, default=str, separators=(",", ":"))
    if len(body) > MAX_ANSWER_CHARS:
        body = (
            body[:MAX_ANSWER_CHARS]
            + f"... [cut at {MAX_ANSWER_CHARS} of {len(body)} characters: pass a smaller page_size "
            "and page with page_token]"
        )
    return f"{title}\n{body}"


# --- the operation table -----------------------------------------------------------

_STR = {"type": "string"}


def _p(kind: dict[str, Any], description: str) -> dict[str, Any]:
    return {**kind, "description": description}


_PAGE = {
    "page_size": _p({"type": "integer", "minimum": 1, "maximum": 500}, "Rows per page (Carta's default when omitted)"),
    "page_token": _p(_STR, "Page cursor: the nextPageToken of the previous answer"),
}
_AS_OF = {"as_of_date": _p(_STR, "State as of this date (YYYY-MM-DD); today when omitted")}
_MODIFIED = {
    "last_modified_after": _p(_STR, "Only rows modified on or after (RFC 3339, e.g. 2026-11-01T00:00:00Z)"),
    "last_modified_before": _p(_STR, "Only rows modified on or before (RFC 3339)"),
}
_TRANSACTION_TYPES = ["option", "rsu", "rsa", "certificate", "warrant", "convertible", "piu", "sar", "phantom"]

#: Tool argument -> Carta query parameter.
_QUERY_NAMES = {
    "page_size": "pageSize",
    "page_token": "pageToken",
    "as_of_date": "asOfDate",
    "last_modified_after": "lastModifiedDatetimeAfter",
    "last_modified_before": "lastModifiedDatetimeBefore",
    "include_canceled": "includeCanceled",
    "type": "type",
}


@dataclass(frozen=True)
class Operation:
    """One tool: its name, the call, its arguments and how it answers."""

    name: str
    summary: str
    method: str
    path: str
    query: dict[str, dict[str, Any]] = field(default_factory=dict)
    path_params: tuple[str, ...] = ()
    body: dict[str, dict[str, Any]] = field(default_factory=dict)
    required: tuple[str, ...] = ()
    write: bool = False
    people: bool = False
    essential: bool = False


def _path_params(path: str) -> tuple[str, ...]:
    return tuple(part[1:-1] for part in path.split("/") if part.startswith("{") and part.endswith("}"))


def _get(
    name: str,
    summary: str,
    path: str,
    *,
    query: dict[str, dict[str, Any]] | None = None,
    required: tuple[str, ...] = (),
    people: bool = False,
    essential: bool = False,
) -> Operation:
    params = _path_params(path)
    return Operation(
        name=name,
        summary=summary,
        method="GET",
        path=path,
        query=dict(query or {}),
        path_params=params,
        required=params + required,
        people=people,
        essential=essential,
    )


_I = "/issuers/{issuer_id}"

READ_OPERATIONS: tuple[Operation, ...] = (
    _get(
        "list_carta_issuers",
        "Companies (issuers) the Carta app reaches, with their issuer_id",
        "/issuers",
        query=_PAGE,
        essential=True,
    ),
    _get("get_carta_issuer", "Issuer profile: legal name, entity type, incorporation, address", _I, essential=True),
    _get(
        "get_carta_capitalization_table",
        "Cap table summary: totals by share class, option pools and warrants, fully diluted shares and ownership",
        _I + "/capitalizationTable",
        query=_AS_OF,
        essential=True,
    ),
    _get(
        "get_carta_stakeholder_capitalization_table",
        "Cap table by stakeholder group and stakeholder: holdings and fully diluted ownership of each holder",
        _I + "/stakeholderCapitalizationTable",
        query={**_AS_OF, **_PAGE},
        people=True,
    ),
    _get(
        "list_carta_share_classes",
        "Share classes: name, prefix, authorized and issued shares, preference, conversion",
        _I + "/shareClasses",
        query={**_AS_OF, **_PAGE},
        essential=True,
    ),
    _get(
        "list_carta_stakeholders",
        "Stakeholders: name, type (individual, entity), relationship, contact",
        _I + "/stakeholders",
        query=_PAGE,
        people=True,
    ),
    _get("get_carta_stakeholder", "One stakeholder", _I + "/stakeholders/{stakeholder_id}", people=True),
    _get(
        "get_carta_stakeholder_equity_summary",
        "One stakeholder's equity summary: shares, options, RSUs, warrants and vesting",
        _I + "/stakeholders/{stakeholder_id}/equitySummary",
        query={**_AS_OF, "include_canceled": _p({"type": "boolean"}, "Include canceled securities")},
        people=True,
    ),
    _get(
        "list_carta_certificates",
        "Share certificates: holder, share class, quantity, issue date, status",
        _I + "/certificates",
        query={**_MODIFIED, **_PAGE},
        people=True,
    ),
    _get("get_carta_certificate", "One share certificate", _I + "/certificates/{certificate_id}", people=True),
    _get(
        "list_carta_option_grants",
        "Option grants: holder, plan, quantity, exercise price, vesting, exercised and outstanding",
        _I + "/optionGrants",
        query={**_MODIFIED, **_PAGE},
        people=True,
    ),
    _get("get_carta_option_grant", "One option grant", _I + "/optionGrants/{option_grant_id}", people=True),
    _get(
        "list_carta_restricted_stock_units",
        "RSU awards: holder, quantity, vesting, settled",
        _I + "/restrictedStockUnits",
        query={**_MODIFIED, **_PAGE},
        people=True,
    ),
    _get("get_carta_restricted_stock_unit", "One RSU award", _I + "/restrictedStockUnits/{rsu_id}", people=True),
    _get(
        "list_carta_restricted_stock_awards",
        "Restricted stock awards: holder, quantity, vesting",
        _I + "/restrictedStockAwards",
        query={**_MODIFIED, **_PAGE},
        people=True,
    ),
    _get("get_carta_restricted_stock_award", "One RSA", _I + "/restrictedStockAwards/{rsa_id}", people=True),
    _get(
        "list_carta_warrants",
        "Warrants: holder, share class, quantity, exercise price, expiry",
        _I + "/warrants",
        query=_PAGE,
        people=True,
    ),
    _get("get_carta_warrant", "One warrant", _I + "/warrants/{warrant_id}", people=True),
    _get(
        "list_carta_convertible_notes",
        "Convertibles (SAFEs and notes): holder, principal, valuation cap, discount, interest, maturity",
        _I + "/convertibleNotes",
        query=_PAGE,
        people=True,
    ),
    _get(
        "get_carta_convertible_note", "One convertible (SAFE or note)", _I + "/convertibleNotes/{note_id}", people=True
    ),
    _get(
        "list_carta_sars",
        "Stock appreciation rights: holder, quantity, base price, vesting",
        _I + "/sars",
        query={**_MODIFIED, **_PAGE},
        people=True,
    ),
    _get(
        "list_carta_pius",
        "Profits interest units: holder, quantity, vesting",
        _I + "/pius",
        query={**_MODIFIED, **_PAGE},
        people=True,
    ),
    _get(
        "list_carta_phantoms",
        "Phantom equity awards: holder, quantity, vesting",
        _I + "/phantoms",
        query={**_MODIFIED, **_PAGE},
        people=True,
    ),
    _get(
        "list_carta_fair_market_values",
        "Fair market values (409A valuations): effective date, price per share, share class",
        _I + "/fairMarketValues",
        query=_PAGE,
        essential=True,
    ),
    _get(
        "list_carta_option_exercises",
        "Option exercises: holder, grant, quantity, date, payment and tax status",
        _I + "/optionExercises",
        query=_PAGE,
        people=True,
    ),
    _get(
        "list_carta_transactions",
        "Transactions of one security type (issuance, exercise, transfer, settlement, cancellation)",
        _I + "/transactions",
        query={"type": {"type": "string", "enum": _TRANSACTION_TYPES, "description": "Security type"}, **_PAGE},
        required=("type",),
        people=True,
    ),
    _get(
        "list_carta_interests",
        "Interests (LLC units) by holder",
        _I + "/interests",
        query={**_AS_OF, **_PAGE},
        people=True,
    ),
    _get(
        "list_carta_vesting_schedule_templates",
        "Vesting schedule templates: cliff, duration, frequency",
        _I + "/vestingScheduleTemplates",
        query=_PAGE,
    ),
    _get(
        "list_carta_points_of_contact",
        "The company's points of contact in Carta",
        _I + "/pointsOfContact",
        query=_PAGE,
        people=True,
    ),
    _get(
        "get_carta_draft_option_grant",
        "One draft option grant and its state",
        _I + "/draftOptionGrantSets/{draft_option_grant_set_id}/draftOptionGrants/{draft_option_grant_id}",
        people=True,
    ),
)

#: Every write: only what Carta's Issuer API documents, built always, asks a
#: person on every call, named with a write verb (a read-only binding withholds it).
WRITE_OPERATIONS: tuple[Operation, ...] = (
    Operation(
        name="create_carta_draft_option_grant",
        summary="Create a draft option grant in a draft option grant set (stays a draft until approved in Carta)",
        method="POST",
        path=_I + "/draftOptionGrantSets/{draft_option_grant_set_id}/draftOptionGrants",
        path_params=("issuer_id", "draft_option_grant_set_id"),
        body={
            "draft_option_grant": _p(
                {"type": "object"},
                "The draft option grant as Carta's DraftOptionGrant object (stakeholder, stockOptionType, quantity, "
                "exercise price, vesting, grant date...)",
            )
        },
        required=("issuer_id", "draft_option_grant_set_id", "draft_option_grant"),
        write=True,
        people=True,
    ),
)


def operations() -> tuple[Operation, ...]:
    """Every operation: the reads, then the writes (each asks a person)."""
    return READ_OPERATIONS + WRITE_OPERATIONS


# --- tools -------------------------------------------------------------------------------


def _schema(op: Operation) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    for name in op.path_params:
        hint = " (list_carta_issuers)" if name == "issuer_id" else ""
        properties[name] = _p(_STR, f"The {name.replace('_', ' ')}{hint}")
    properties.update(op.query)
    properties.update(op.body)
    schema: dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": False}
    if op.required:
        schema["required"] = list(op.required)
    return schema


def _description(op: Operation) -> str:
    text = f"{op.summary} (Carta {op.method} /v1alpha1{op.path})."
    if op.write:
        text += " Write: asks a person on every call."
    if op.people:
        text += PEOPLE_DATA
    return text


def _fill_path(op: Operation, kwargs: dict[str, Any]) -> tuple[str, str | None]:
    path = op.path
    for name in op.path_params:
        value = kwargs.get(name)
        if value is None or str(value).strip() == "":
            return "", f"Error: {name} is required."
        path = path.replace("{" + name + "}", seg(value))
    return path, None


def _make_handler(client: CartaClient, op: Operation) -> Callable[..., Awaitable[str]]:
    action = op.summary[0].lower() + op.summary[1:]

    async def handler(**kwargs: Any) -> str:
        path, err = _fill_path(op, kwargs)
        if err:
            return err
        for name in op.required:
            if name not in op.path_params and kwargs.get(name) in (None, "", [], {}):
                return f"Error: {name} is required."
        query = {_QUERY_NAMES.get(name, name): kwargs[name] for name in op.query if name in kwargs}
        payload: dict[str, Any] | None = None
        if op.method != "GET":
            payload = kwargs.get("draft_option_grant") if "draft_option_grant" in op.body else None
        resp, err = await client.request(op.method, path, action, params=query, body=payload)
        if err or resp is None:
            return err or f"Error: {PROVIDER} answered nothing while trying to {action}."
        title = f"{PROVIDER}: {op.summary}{_page_note(resp.data)}"
        if resp.data is None and op.method != "GET":
            return f"{title}: done."
        return render(title, resp.data)

    return handler


#: What an operation does when its HTTP method does not say it.
_EFFECTS: dict[str, ToolEffects] = {
    "create_carta_draft_option_grant": Effects.DRAFTS,
}


def build_operation_tools(client: CartaClient, executor: CallableToolExecutor) -> list[ToolDefinition]:
    """A tool per operation of the table, handlers registered."""
    tools: list[ToolDefinition] = []
    for op in operations():
        executor.register(op.name, _make_handler(client, op))
        tools.append(
            ToolDefinition(
                name=op.name,
                effects=_EFFECTS.get(op.name, effects_of_method(op.method)),
                description=_description(op),
                input_schema=_schema(op),
                source=SOURCE,
                priority=0 if op.essential else (2 if op.write else 1),
                always_ask=op.write,
            )
        )
    return tools
