"""Legora (legora.com), the collaborative legal AI platform.

Two surfaces, one provider:

* the **Public API** (``https://api.{eu,us,ap,au}.legora.com/api/v1``), an
  organisation API key a Legora admin creates (Settings > Advanced > Keys),
  scoped and valid 90 or 365 days: one typed tool per documented operation
  (:mod:`.operations`, the single table the tools are built from, and the
  coverage matrix ``dev-docs/reference/legora-api-coverage.md``);
* **Ask Legora**, the remote MCP server ``https://mcp.legora.com/mcp``, signed
  in per user with OAuth 2.1 (``https://token.legora.com``, PKCE S256, scope
  ``agent:invoke``; the platform registers itself as a client, RFC 7591):
  ``ask_legora`` asks Legora's agent and answers with the link to its thread.

An integration is one or the other (its ``auth_type``): an API key one offers
the Public API tools, an OAuth one offers ``ask_legora``. The tool of the
other mode is not offered at all.

The stored token is ``base_url||mode||credential`` (``integration_tools``
writes it from the region and the auth type); a bare credential is an EU API
key.

Writes are named with a write verb (a read-only binding withholds them);
the deletes and the legal hold sync ask a person on every call. Rate limit:
300 requests a minute per organisation, one shared limiter per credential;
429 and 503 are retried after ``Retry-After``, reads and Legora's resend-safe
writes after a gateway error too. Everything Legora returns is third-party
content: it goes to the model inside an untrusted block, and the credential
is never logged nor echoed.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable
from typing import Any

import httpx

from app.core.egress import egress_client
from app.integrations.file_delivery import deliver_file, file_content_type
from app.integrations.http import (
    TRANSIENT_RETRY_STATUSES,
    RateLimiter,
    app_token_cache_key,
    get_shared_rate_limiter,
    safe_request,
)
from app.integrations.providers.legora.operations import OPERATIONS, Operation, covered_routes
from app.services.content_safety import wrap_untrusted
from app.tools.base import CallableToolExecutor, ToolDefinition, ToolResult

__all__ = [
    "MCP_URL",
    "OPERATIONS",
    "REGION_BASE_URLS",
    "build_tools",
    "compose_token",
    "covered_routes",
    "resolve_base_url",
    "split_token",
    "validate_connection",
]

PROVIDER = "Legora"
SOURCE = "integration:legora"
DEFAULT_BASE_URL = "https://api.eu.legora.com/api/v1"
REGION_BASE_URLS = {
    "eu": DEFAULT_BASE_URL,
    "us": "https://api.us.legora.com/api/v1",
    "ap": "https://api.ap.legora.com/api/v1",
    "au": "https://api.au.legora.com/api/v1",
}
MCP_URL = "https://mcp.legora.com/mcp"
MODE_API_KEY = "api_key"
MODE_OAUTH = "oauth"
#: 300 requests per 60 seconds per organisation.
_RATE_PER_SECOND = 4.5
_BURST = 15.0
_MAX_CONCURRENCY = 6
_TIMEOUT = 60.0
#: Ask Legora answers within about 20 s; the tool waits a little longer.
_ASK_TIMEOUT = 45.0
#: Longest answer body handed to the model; the rest is counted.
_MAX_BODY_CHARS = 40_000
#: Pages a ``max_pages`` read walks at most.
_MAX_PAGES = 20
#: Export polling: Legora prepares the zip asynchronously.
_EXPORT_WAIT_SECONDS = 20.0
_EXPORT_POLL_SECONDS = 4.0
_EXPECTED = {303, 400, 401, 403, 404, 409, 422, 429, 500, 503}


def resolve_base_url(region: str | None) -> str:
    """The API base for the *region* chosen on the integration (EU by default)."""
    value = (region or "").strip().lower()
    if value.startswith("https://"):
        host = value.rstrip("/")
        return host if host in REGION_BASE_URLS.values() else DEFAULT_BASE_URL
    return REGION_BASE_URLS.get(value, DEFAULT_BASE_URL)


def compose_token(region: str | None, auth_type: str | None, credential: str) -> str:
    """The stored token the tools read: ``base_url||mode||credential``."""
    mode = MODE_OAUTH if (auth_type or "") == MODE_OAUTH else MODE_API_KEY
    return f"{resolve_base_url(region)}||{mode}||{credential}"


def split_token(token: str) -> tuple[str, str, str]:
    """``(base_url, mode, credential)`` from the stored token."""
    raw = (token or "").strip()
    parts = raw.split("||", 2)
    if len(parts) == 3:
        mode = MODE_OAUTH if parts[1].strip() == MODE_OAUTH else MODE_API_KEY
        return resolve_base_url(parts[0]), mode, parts[2].strip()
    if len(parts) == 2:
        return resolve_base_url(parts[0]), MODE_API_KEY, parts[1].strip()
    return DEFAULT_BASE_URL, MODE_API_KEY, raw


def _host(url: str) -> str:
    return url.split("//", 1)[-1].split("/", 1)[0]


def _region_of(base_url: str) -> str:
    for region, url in REGION_BASE_URLS.items():
        if url == base_url:
            return region.upper()
    return "EU"


def _error_detail(resp: httpx.Response | None, err: str, *, base_url: str, scope: str = "") -> str:
    """A refusal the model can act on: the scope a 403 needs, the region a 401 may mean."""
    if resp is None:
        return err if err.startswith("Error") else f"Error: {err}"
    message = ""
    with contextlib.suppress(ValueError):
        data = resp.json()
        if isinstance(data, dict):
            message = str(data.get("message") or data.get("error") or data.get("detail") or "")
    status = resp.status_code
    line = f"Error: Legora answered HTTP {status}."
    if status == 401:
        line += (
            f" The API key is invalid, revoked or expired, or it belongs to another region: Legora keys work in "
            f"their organisation's region only, and this integration calls {_host(base_url)} "
            f"({_region_of(base_url)}). Check the key's expiry in Legora Settings and the integration's region."
        )
    elif status == 403:
        line += (
            f" The API key lacks the scope {scope} or the feature is not enabled for the organisation "
            f"(Legal Holds, AI actions content). A Legora admin grants it on a new key."
            if scope
            else " The API key lacks the scope this route needs, or the feature is not enabled."
        )
    elif status == 404:
        line += " Not found: check the id (and clientId for a matter id shared by several clients)."
    elif status == 429:
        line += " Rate limit (300 requests a minute) still exceeded after the retries: wait a minute."
    elif status == 503:
        line += " Legora authentication is temporarily unavailable: retry later."
    if message:
        line += "\n" + wrap_untrusted(message[:500], f"{PROVIDER} error message")
    return line


class LegoraClient:
    """One credential's access to the Public API: limiter, retries, errors."""

    def __init__(self, token: str) -> None:
        self.base_url, self.mode, self.credential = split_token(token)

    def _limiter(self) -> RateLimiter:
        return get_shared_rate_limiter(
            f"legora:{app_token_cache_key('legora', self.credential)}",
            rate=_RATE_PER_SECOND,
            capacity=_BURST,
            max_concurrency=_MAX_CONCURRENCY,
        )

    async def request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: Any = None,
        scope: str = "",
        replay_safe: bool = False,
        action: str = "",
    ) -> tuple[httpx.Response | None, str | None]:
        """Send one request; ``(response, None)`` or ``(response or None, error)``."""
        if not self.credential:
            return None, "Error: the Legora integration has no API key."
        method = method.upper()
        kwargs: dict[str, Any] = {
            "headers": {"Authorization": f"Bearer {self.credential}", "Accept": "application/json"},
            "retry_statuses": frozenset({503}),
        }
        if query:
            kwargs["params"] = {key: _query_value(value) for key, value in query.items() if value is not None}
        if body is not None and method != "GET":
            kwargs["json"] = body
        if method == "GET" or replay_safe:
            kwargs["retry_statuses"] = TRANSIENT_RETRY_STATUSES | {500}
        async with self._limiter().slot(), egress_client(timeout=_TIMEOUT) as client:
            resp, err = await safe_request(
                client,
                method.lower(),
                f"{self.base_url}{path}",
                PROVIDER,
                action or f"{method} {path}",
                expected_statuses=_EXPECTED,
                **kwargs,
            )
        if resp is not None and resp.status_code == 303:
            return resp, None
        if err:
            return resp, _error_detail(resp, err, base_url=self.base_url, scope=scope)
        return resp, None


def _query_value(value: Any) -> Any:
    if isinstance(value, bool):
        return "true" if value else "false"
    return value


def _dump(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=1, default=str)


def _render(status: int, data: Any, label: str, note: str = "") -> str:
    """The answer for the model: status, then the body in an untrusted block."""
    text = data if isinstance(data, str) else _dump(data)
    shown = text[:_MAX_BODY_CHARS]
    more = len(text) - len(shown)
    head = f"Legora HTTP {status} ({label})." + (f" {note}" if note else "")
    tail = f"\n[{more} more characters not shown: narrow the query (filters, limit, cursor).]" if more > 0 else ""
    return head + "\n" + wrap_untrusted(shown, f"{PROVIDER} {label}") + tail


def _body_of(resp: httpx.Response) -> Any:
    if resp.status_code == 204 or not resp.content:
        return None
    try:
        return resp.json()
    except ValueError:
        return resp.text


def _next_page(op: Operation, data: Any) -> dict[str, Any] | None:
    """The query of the next page, ``None`` on the last one."""
    if not isinstance(data, dict):
        return None
    if op.paging == "cursor":
        cursor = data.get("nextCursor")
        return {"cursor": cursor} if cursor else None
    if op.paging == "offset":
        offset = data.get("nextOffset")
        return {"offset": offset} if isinstance(offset, int) else None
    if op.paging == "keyset":
        cursor = data.get("cursor")
        if isinstance(cursor, dict) and cursor.get("id"):
            return {"cursorId": cursor.get("id"), "cursorCreatedAt": cursor.get("createdAt")}
    return None


def _split_args(op: Operation, kwargs: dict[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any], str | None]:
    """``(path, query, body, error)`` from the tool's arguments."""
    path = op.path
    query: dict[str, Any] = {}
    body: dict[str, Any] = {}
    for param in op.params:
        value = kwargs.get(param.argument)
        if value is None or value == "":
            if param.required:
                return path, query, body, f"Error: {param.argument} is required."
            continue
        if param.where == "path":
            text = str(value).strip()
            if not text or "/" in text or ".." in text or "?" in text:
                return path, query, body, f"Error: {param.argument} must be an id."
            path = path.replace("{" + param.name + "}", httpx.URL("", path=text).raw_path.decode())
        elif param.where == "query":
            query[param.name] = value
        else:
            body[param.name] = value
    return path, query, body, None


def _operation_handler(op: Operation, client: LegoraClient, persist_file_fn: Any) -> Callable[..., Any]:
    async def handler(**kwargs: Any) -> str | ToolResult:
        if client.mode != MODE_API_KEY:
            return (
                f"Error: {op.tool} needs a Legora API key integration; this one is signed in with OAuth "
                "(Ask Legora only)."
            )
        max_pages = kwargs.pop("max_pages", None)
        path, query, body, error = _split_args(op, kwargs)
        if error:
            return error
        if op.tool == "export_legora_legal_hold_snapshot":
            return await _export_snapshot(client, op, path, persist_file_fn)
        if op.tool == "get_legora_snapshot_export":
            return await _check_export(client, op, path, persist_file_fn)
        pages_wanted = 1
        if op.paging and max_pages not in (None, ""):
            try:
                pages_wanted = max(1, min(int(max_pages), _MAX_PAGES))
            except (TypeError, ValueError):
                return f"Error: max_pages is a number from 1 to {_MAX_PAGES}."
        resp, err = await client.request(
            op.method,
            path,
            query=query or None,
            body=body if op.method != "GET" else None,
            scope=op.scope,
            replay_safe=op.replay_safe,
            action=op.tool,
        )
        if err:
            return err
        if resp is None:
            return "Error: Legora gave no answer."
        data = _body_of(resp)
        if data is None:
            return f"Done: Legora answered HTTP {resp.status_code} with no content."
        if pages_wanted == 1 or not op.items_key:
            note = ""
            nxt = _next_page(op, data)
            if nxt and op.paging:
                note = f"More pages: pass {', '.join(f'{k}={v}' for k, v in nxt.items())} (or max_pages)."
            return _render(resp.status_code, data, op.tool, note)
        items = list(data.get(op.items_key) or []) if isinstance(data, dict) else []
        pages = 1
        nxt = _next_page(op, data)
        while nxt and pages < pages_wanted:
            page_query = {**query, **nxt}
            resp, err = await client.request(
                op.method, path, query=page_query, scope=op.scope, action=f"{op.tool} page {pages + 1}"
            )
            if err:
                return err + f"\n({len(items)} item(s) read on {pages} page(s) before the error.)"
            if resp is None:
                break
            page = _body_of(resp)
            pages += 1
            if not isinstance(page, dict):
                break
            items.extend(page.get(op.items_key) or [])
            nxt = _next_page(op, page)
        note = f"{len(items)} item(s) over {pages} page(s)."
        if nxt:
            note += f" More remain: pass {', '.join(f'{k}={v}' for k, v in nxt.items())}."
        return _render(200, {op.items_key: items}, op.tool, note)

    handler.__name__ = op.tool
    return handler


async def _download_export(
    client: LegoraClient, location: str, snapshot_label: str, persist_file_fn: Any
) -> str | ToolResult:
    if not location.startswith("https://"):
        return "Error: Legora answered a download location that is not https."
    async with egress_client(timeout=_TIMEOUT * 3, follow_redirects=True) as raw:
        fetched, fetch_err = await safe_request(raw, "get", location, PROVIDER, "download snapshot export")
    if fetch_err or fetched is None:
        return f"Error: the snapshot export download failed: {fetch_err}"
    name = f"legora-legal-hold-{snapshot_label}.zip"
    return await deliver_file(
        data=fetched.content,
        filename=name,
        content_type=file_content_type(fetched.headers.get("content-type"), name),
        source=PROVIDER,
        persist_file_fn=persist_file_fn,
        notes=["A legal hold export is preserved evidence: keep it where the hold requires."],
    )


async def _check_export(client: LegoraClient, op: Operation, path: str, persist_file_fn: Any) -> str | ToolResult:
    resp, err = await client.request("GET", path, scope=op.scope, action=op.tool)
    if err:
        return err
    if resp is None:
        return "Error: Legora gave no answer."
    if resp.status_code == 303:
        snapshot = path.split("/snapshots/", 1)[-1].split("/", 1)[0]
        return await _download_export(client, resp.headers.get("Location", ""), snapshot, persist_file_fn)
    data = _body_of(resp)
    status = data.get("status") if isinstance(data, dict) else ""
    note = "Still processing: check again in a few seconds." if status == "processing" else ""
    if status == "failed":
        note = "The export failed: start a new one with export_legora_legal_hold_snapshot."
    return _render(resp.status_code, data, op.tool, note)


async def _export_snapshot(client: LegoraClient, op: Operation, path: str, persist_file_fn: Any) -> str | ToolResult:
    resp, err = await client.request("POST", path, scope=op.scope, replay_safe=False, action=op.tool)
    if err:
        return err
    if resp is None:
        return "Error: Legora gave no answer."
    data = _body_of(resp)
    export_id = str(data.get("exportId") or "") if isinstance(data, dict) else ""
    if not export_id:
        return _render(resp.status_code, data, op.tool, "Legora answered no exportId.")
    status_path = f"{path}/{export_id}"
    waited = 0.0
    while waited < _EXPORT_WAIT_SECONDS:
        await asyncio.sleep(_EXPORT_POLL_SECONDS)
        waited += _EXPORT_POLL_SECONDS
        result = await _check_export(client, op, status_path, persist_file_fn)
        if not isinstance(result, str) or "Still processing" not in result:
            return result
    snapshot = path.split("/snapshots/", 1)[-1].split("/", 1)[0]
    return (
        f"Export {export_id} started and still processing after {int(waited)} s: call get_legora_snapshot_export "
        f"with snapshot_id {snapshot} and export_id {export_id}."
    )


def _schema_of(op: Operation) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    required: list[str] = []
    for param in op.params:
        properties[param.argument] = dict(param.schema)
        if param.required:
            required.append(param.argument)
    if op.paging and op.items_key:
        properties["max_pages"] = {
            "type": "integer",
            "minimum": 1,
            "maximum": _MAX_PAGES,
            "description": f"Follow the next pages and merge the items, at most {_MAX_PAGES} (default 1).",
        }
    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


def _definition(op: Operation) -> ToolDefinition:
    description = f"{op.description} Legora {op.method} /api/v1{op.path}, scope {op.scope}."
    return ToolDefinition(
        name=op.tool,
        description=description,
        input_schema=_schema_of(op),
        source=SOURCE,
        priority=1 if op.write else 0,
        read_only=not op.write,
        always_ask=op.always_ask,
    )


# ── Ask Legora (MCP) ─────────────────────────────────────────────────────


def _pick_ask_tool(tools: list[Any]) -> Any | None:
    """The server's Ask Legora tool: the one whose name reads 'ask', else the only one."""
    for tool in tools:
        name = str(getattr(tool, "name", "")).lower().replace(" ", "_").replace("-", "_")
        if name.startswith("ask") or "ask_legora" in name:
            return tool
    return tools[0] if len(tools) == 1 else None


def _ask_arguments(schema: dict[str, Any], task: str, project: str, jurisdictions: list[str]) -> dict[str, Any]:
    """The call arguments, named as the server's own input schema names them."""
    props = schema.get("properties") if isinstance(schema, dict) else None
    props = props if isinstance(props, dict) else {}
    names = {name.lower(): name for name in props}
    args: dict[str, Any] = {}
    for candidate in ("task", "question", "query", "prompt", "message"):
        if candidate in names:
            args[names[candidate]] = task
            break
    else:
        args["task"] = task
    if project:
        for candidate in ("project", "project_id", "projectid", "project_name"):
            if candidate in names:
                args[names[candidate]] = project
                break
        else:
            args["project"] = project
    if jurisdictions:
        key = next((names[c] for c in ("jurisdictions", "jurisdiction") if c in names), "jurisdictions")
        kind = props.get(key, {}).get("type") if isinstance(props.get(key), dict) else "array"
        args[key] = jurisdictions[0] if kind == "string" else jurisdictions
    return args


async def _mcp_session_call(credential: str, fn: Callable[[Any], Any]) -> Any:
    """Open one MCP session on Ask Legora with the user's OAuth token and run *fn* in it."""
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    from app.tools.mcp_client import mcp_http_client_factory

    async with (
        streamablehttp_client(
            url=MCP_URL,
            headers={"Authorization": f"Bearer {credential}"},
            timeout=_ASK_TIMEOUT,
            httpx_client_factory=mcp_http_client_factory(None),
        ) as (read, write, *_),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        return await fn(session)


def _mcp_error(exc: BaseException) -> str:
    text = f"{type(exc).__name__}: {exc}"
    if "401" in text or "Unauthorized" in text:
        return (
            "Error: Ask Legora refused the sign-in (HTTP 401): the OAuth grant expired or was revoked, "
            "or Ask Legora is not enabled for the organisation (Legora support enables it). Authorize the "
            "integration again."
        )
    if "403" in text:
        return "Error: Ask Legora answered HTTP 403: the signed-in user may not use Ask Legora."
    return f"Error: Ask Legora could not be reached ({type(exc).__name__})."


def _content_text(result: Any) -> str:
    parts: list[str] = []
    for item in getattr(result, "content", None) or []:
        text = getattr(item, "text", None)
        if isinstance(text, str):
            parts.append(text)
        elif getattr(item, "type", "") == "resource_link":
            parts.append(f"{getattr(item, 'name', '')} {getattr(item, 'uri', '')}".strip())
    return "\n".join(parts).strip()


def _ask_definition() -> ToolDefinition:
    return ToolDefinition(
        name="ask_legora",
        description=(
            "Ask Legora's legal AI a question or task (research, drafting, review) as the signed-in Legora user. "
            "Waits about 20 s and answers with Legora's reply and the link to the thread in Legora."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "The question or task, in full."},
                "project": {"type": "string", "description": "A Legora project to work in (optional)."},
                "jurisdictions": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 2,
                    "description": "One or two jurisdictions, e.g. France, England and Wales (optional).",
                },
            },
            "required": ["task"],
        },
        source=SOURCE,
        priority=0,
    )


def build_tools(token: str, executor: CallableToolExecutor, **kwargs: Any) -> list[ToolDefinition]:
    """The Legora tools of the stored *token*: Public API ones for a key, ``ask_legora`` for OAuth."""
    client = LegoraClient(token)
    persist_file_fn = kwargs.get("persist_file_fn")
    if client.mode == MODE_OAUTH:

        async def ask_legora(task: str, project: str = "", jurisdictions: list[str] | None = None) -> str:
            text = (task or "").strip()
            if not text:
                return "Error: task is empty."
            places = [str(j).strip() for j in (jurisdictions or []) if str(j).strip()]
            if len(places) > 2:
                return "Error: Ask Legora takes one or two jurisdictions."
            if not client.credential:
                return "Error: the Legora integration is not authorized yet: Authorize it with Legora."

            async def call(session: Any) -> Any:
                listed = await session.list_tools()
                tool = _pick_ask_tool(list(listed.tools))
                if tool is None:
                    names = ", ".join(str(t.name) for t in listed.tools) or "none"
                    return f"Error: the Ask Legora tool is not offered by the server (tools: {names})."
                args = _ask_arguments(getattr(tool, "inputSchema", {}) or {}, text, project.strip(), places)
                return await session.call_tool(tool.name, args)

            try:
                async with asyncio.timeout(_ASK_TIMEOUT + 15):
                    result = await _mcp_session_call(client.credential, call)
            except TimeoutError:
                return "Error: Ask Legora did not answer in time; the thread may still complete in Legora."
            except Exception as exc:  # the SDK raises transport errors as several types
                return _mcp_error(exc)
            if isinstance(result, str):
                return result
            body = _content_text(result) or "(no text in the answer)"
            if getattr(result, "isError", False):
                return "Error: Ask Legora answered an error.\n" + wrap_untrusted(body[:2000], "Ask Legora error")
            return _render(200, body, "Ask Legora answer")

        executor.register("ask_legora", ask_legora)
        return [_ask_definition()]

    tools: list[ToolDefinition] = []
    for op in OPERATIONS:
        executor.register(op.tool, _operation_handler(op, client, persist_file_fn))
        tools.append(_definition(op))
    return tools


async def validate_connection(token: str) -> tuple[bool, str]:
    """Test Connection: a one-row read with the key, or an MCP session with the OAuth grant."""
    client = LegoraClient(token)
    if client.mode == MODE_OAUTH:
        if not client.credential:
            return False, "Not authorized yet: Authorize the integration with Legora."

        async def listed(session: Any) -> Any:
            return await session.list_tools()

        try:
            result = await _mcp_session_call(client.credential, listed)
        except Exception as exc:
            return False, _mcp_error(exc).removeprefix("Error: ")
        tool = _pick_ask_tool(list(result.tools))
        if tool is None:
            return False, "Signed in, but the server offers no Ask Legora tool."
        return True, f"Ask Legora is connected ({_host(MCP_URL)}, tool '{tool.name}')"
    host = _host(client.base_url)
    resp, err = await client.request("GET", "/projects", query={"limit": 1}, scope="projects:read", action="test")
    if err and resp is not None and resp.status_code == 403:
        return True, (
            f"Legora accepted the key on {host} ({_region_of(client.base_url)}); it lacks projects:read, "
            "so the tools of that scope will be refused."
        )
    if err:
        return False, err.removeprefix("Error: ").split("\n", 1)[0]
    return True, f"Legora is connected on {host} ({_region_of(client.base_url)}): the key reads the projects"

