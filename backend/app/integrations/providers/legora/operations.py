"""The Legora Public API, one entry per documented operation.

Source: https://support.legora.com/api/index.md and every page under "API
Docs" of https://support.legora.com/llms.txt (read 18 Dec 2026). The tools
of :mod:`app.integrations.providers.legora` are built from this table alone,
so an operation Legora documents later is one row here, and
``tests/test_legora_provider.py`` checks every row reaches a tool.

Each row names the tool, the route, the scope Legora asks for (a 403 names
it back to the model), the parameters with their JSON schema, how a page
answers its next cursor and whether the call may be replayed after a
gateway error (every Legora write is documented as safe to resend).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

__all__ = ["OPERATIONS", "Operation", "Param", "covered_routes"]


@dataclass(frozen=True)
class Param:
    """One parameter of an operation: where it goes and its schema."""

    name: str
    where: str  # "path" | "query" | "body"
    schema: dict[str, Any]
    required: bool = False
    #: The tool argument; Legora's own name (camelCase) when empty.
    arg: str = ""

    @property
    def argument(self) -> str:
        return self.arg or self.name


@dataclass(frozen=True)
class Operation:
    """A documented route of the Legora Public API."""

    tool: str
    method: str
    path: str
    scope: str
    description: str
    params: tuple[Param, ...] = ()
    #: The key of the list in a page, for ``max_pages`` (empty: one call).
    items_key: str = ""
    #: How the next page is asked: "cursor" (``nextCursor`` -> ``cursor``),
    #: "offset" (``nextOffset`` -> ``offset``), "keyset" (``cursor`` object
    #: -> ``cursorId`` / ``cursorCreatedAt``).
    paging: str = ""
    #: Legora documents a resend as safe: retried after 500 / 502 / 503 / 504.
    replay_safe: bool = True
    #: Every call asks a person (a delete, a legal hold change).
    always_ask: bool = False
    write: bool = False
    extra: dict[str, Any] = field(default_factory=dict)


_UUID = {"type": "string", "format": "uuid"}
_STR = {"type": "string"}
_BOOL = {"type": "boolean"}
_DATE_TIME = {"type": "string", "format": "date-time", "description": "ISO 8601, e.g. 2026-12-01T00:00:00Z."}
_DATE = {"type": "string", "format": "date", "description": "YYYY-MM-DD."}


def _cursor(limit_max: int) -> tuple[Param, ...]:
    return (
        Param("cursor", "query", {"type": "string", "description": "nextCursor of the previous page."}),
        Param("limit", "query", {"type": "integer", "minimum": 1, "maximum": limit_max}),
    )


_RESOURCE_TYPES = [
    "agent",
    "assistant",
    "editor",
    "tabular_review",
    "monitor",
    "playbook",
    "document",
    "search",
    "translation",
    "voice_transcription",
    "language_detection",
]
_APPLICATIONS = ["web", "mobile", "word", "outlook", "excel", "email", "slack", "teams", "mcp", "public_api"]
_ORIGINS = [
    "agent",
    "assistant",
    "editor",
    "tabular_review",
    "monitors",
    "lists",
    "documents",
    "search",
    "translation",
    "voice_transcription",
    "playbooks",
]


def _ai_filters(action_types: list[str]) -> tuple[Param, ...]:
    return (
        Param("from", "query", _DATE_TIME, arg="from_time"),
        Param("to", "query", _DATE_TIME, arg="to_time"),
        Param("userId", "query", _UUID),
        Param("projectId", "query", _UUID),
        Param("resourceId", "query", _UUID),
        Param("resourceType", "query", {"type": "string", "enum": _RESOURCE_TYPES}),
        Param("actionType", "query", {"type": "string", "enum": action_types}),
        Param("application", "query", {"type": "string", "enum": _APPLICATIONS}),
        Param("origin", "query", {"type": "string", "enum": _ORIGINS}),
    )


_MATTER_FILTERS = (
    Param("search", "query", {"type": "string", "description": "Text in the matter or client id or name."}),
    Param("disabled", "query", _BOOL),
    Param("hasProject", "query", _BOOL),
    Param("clientId", "query", _STR),
)

_MATTER_WRITE = {
    "type": "array",
    "minItems": 1,
    "items": {
        "type": "object",
        "properties": {
            "clientMatterId": {"type": "string", "minLength": 1},
            "clientId": {"type": "string", "minLength": 1},
            "matterName": _STR,
            "clientName": _STR,
            "disabled": _BOOL,
        },
        "required": ["clientMatterId", "clientId"],
    },
    "description": "Matters to create or update, matched on clientMatterId + clientId; a field left out keeps its value.",
}

OPERATIONS: tuple[Operation, ...] = (
    # ── Client matters ────────────────────────────────────────────────
    Operation(
        "list_legora_matters",
        "GET",
        "/matters",
        "matters:read",
        "List or search the client matters.",
        (
            *_MATTER_FILTERS,
            Param("cursor", "query", {"type": "string", "description": "nextCursor of the previous page."}),
            Param("offset", "query", {"type": "integer", "minimum": 0}),
            Param("limit", "query", {"type": "integer", "minimum": 1, "maximum": 10000}),
        ),
        items_key="matters",
        paging="cursor",
    ),
    Operation(
        "get_legora_matter",
        "GET",
        "/matters/{clientMatterId}",
        "matters:read",
        "Read one client matter by its clientMatterId (clientId when the id is shared by several clients).",
        (Param("clientMatterId", "path", _STR, required=True), Param("clientId", "query", _STR)),
    ),
    Operation(
        "list_legora_matters_metadata",
        "GET",
        "/matters/metadata",
        "matters:read",
        "List the metadata of the client matters: their projects and the people who used them.",
        (
            *_MATTER_FILTERS,
            Param("offset", "query", {"type": "integer", "minimum": 0}),
            Param("limit", "query", {"type": "integer", "minimum": 1, "maximum": 10000}),
        ),
        items_key="matters",
        paging="offset",
    ),
    Operation(
        "get_legora_matter_metadata",
        "GET",
        "/matters/{clientMatterId}/metadata",
        "matters:read",
        "Read the metadata of one client matter: its projects and the people who used them.",
        (Param("clientMatterId", "path", _STR, required=True), Param("clientId", "query", _STR)),
    ),
    Operation(
        "create_or_update_legora_matters",
        "POST",
        "/matters",
        "matters:write",
        "Create or update client matters in one batch.",
        (Param("matters", "body", _MATTER_WRITE, required=True),),
        write=True,
    ),
    Operation(
        "delete_legora_matters",
        "DELETE",
        "/matters",
        "matters:write",
        "Permanently delete client matters (1 to 1,000); a matter still attached to a project is refused. "
        "dry_run=true shows the plan without deleting. Cannot be undone.",
        (
            Param(
                "matters",
                "body",
                {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 1000,
                    "items": {
                        "type": "object",
                        "properties": {"clientMatterId": {"type": "string", "minLength": 1}, "clientId": _STR},
                        "required": ["clientMatterId"],
                    },
                },
                required=True,
            ),
            Param("dryRun", "body", _BOOL, arg="dry_run"),
        ),
        write=True,
        always_ask=True,
    ),
    Operation(
        "delete_legora_clients",
        "DELETE",
        "/clients",
        "matters:write",
        "Permanently delete clients (1 to 100) with their matters and Portals. dry_run=true shows the plan "
        "without deleting. Cannot be undone.",
        (
            Param(
                "clients",
                "body",
                {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 100,
                    "items": {"type": "object", "properties": {"clientId": _STR}, "required": ["clientId"]},
                },
                required=True,
            ),
            Param("dryRun", "body", _BOOL, arg="dry_run"),
        ),
        write=True,
        always_ask=True,
    ),
    # ── Members and roles ─────────────────────────────────────────────
    Operation(
        "list_legora_users",
        "GET",
        "/users",
        "users:read",
        "List the members of the organisation with their role, status and last sign-in.",
        (*_cursor(1000), Param("email", "query", {"type": "string", "format": "email"})),
        items_key="data",
        paging="cursor",
    ),
    Operation(
        "get_legora_user",
        "GET",
        "/users/{userId}",
        "users:read",
        "Read one member by user id.",
        (Param("userId", "path", _UUID, required=True),),
    ),
    # ── Groups ────────────────────────────────────────────────────────
    Operation(
        "list_legora_groups",
        "GET",
        "/groups",
        "groups:read",
        "List the groups with their member counts.",
        _cursor(1000),
        items_key="data",
        paging="cursor",
    ),
    Operation(
        "list_legora_group_members",
        "GET",
        "/groups/{id}/members",
        "groups:read",
        "List the members of a group.",
        (Param("id", "path", _UUID, required=True, arg="group_id"), *_cursor(1000)),
        items_key="data",
        paging="cursor",
    ),
    # ── Audit logs ────────────────────────────────────────────────────
    Operation(
        "list_legora_audit_logs",
        "GET",
        "/audit-logs",
        "audit-logs:read",
        "List the organisation's audit log entries between two dates.",
        (Param("from", "query", _DATE, arg="from_date"), Param("to", "query", _DATE, arg="to_date"), *_cursor(1000)),
        items_key="data",
        paging="cursor",
    ),
    # ── AI actions ────────────────────────────────────────────────────
    Operation(
        "list_legora_ai_action_activity",
        "GET",
        "/ai-actions/activity",
        "ai-actions:read",
        "List AI action activity (who used which AI feature, where, when): a 30-day window, about 26 h behind.",
        (
            *_ai_filters(
                [
                    "agent.turn",
                    "agent.improve_prompt",
                    "agent.chat_title",
                    "assistant.turn",
                    "tabular_review.cell",
                    "playbook.optimize_rule",
                    "document.processed",
                    "search.query",
                    "translation.completed",
                    "voice_transcription.transcribe",
                    "language_detection.detect",
                    "monitor.article",
                    "monitor.improve_instructions",
                    "editor.ask",
                ]
            ),
            *_cursor(500),
        ),
        items_key="data",
        paging="cursor",
    ),
    Operation(
        "list_legora_ai_action_content",
        "GET",
        "/ai-actions/content",
        "ai-actions-content:read",
        "List AI actions with their prompts and answers: a 30-day window, about 26 h behind.",
        (
            *_ai_filters(
                [
                    "agent.turn",
                    "assistant.turn",
                    "tabular_review.cell",
                    "monitor.article",
                    "monitor.improve_instructions",
                ]
            ),
            *_cursor(25),
        ),
        items_key="data",
        paging="cursor",
    ),
    Operation(
        "get_legora_ai_action_content",
        "GET",
        "/ai-actions/content/{actionId}",
        "ai-actions-content:read",
        "Read the prompt, answer and sources of one AI action.",
        (Param("actionId", "path", _STR, required=True, arg="action_id"),),
    ),
    # ── Projects ──────────────────────────────────────────────────────
    Operation(
        "list_legora_projects",
        "GET",
        "/projects",
        "projects:read",
        "List the projects with their client and matter.",
        _cursor(1000),
        items_key="data",
        paging="cursor",
    ),
    # ── Legal holds ───────────────────────────────────────────────────
    Operation(
        "sync_legora_legal_holds",
        "POST",
        "/legal-holds/sync",
        "legal-holds:write",
        "Put people on legal hold or release them, by email (only the rows sent are changed).",
        (
            Param(
                "rows",
                "body",
                {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "properties": {
                            "email": {"type": "string", "format": "email"},
                            "isOnHold": _BOOL,
                            "metadata": {
                                "type": "object",
                                "additionalProperties": {"type": "string"},
                                "description": "At most 10 keys.",
                            },
                        },
                        "required": ["email", "isOnHold"],
                    },
                },
                required=True,
            ),
        ),
        write=True,
        always_ask=True,
    ),
    Operation(
        "list_legora_legal_holds",
        "GET",
        "/legal-holds",
        "legal-holds:read",
        "List the legal holds with their status counts.",
        (
            Param("status", "query", {"type": "string", "enum": ["active", "released"]}),
            Param("sortDirection", "query", {"type": "string", "enum": ["asc", "desc"]}),
            Param("pageSize", "query", {"type": "integer", "minimum": 1, "maximum": 100}),
            Param("cursorId", "query", _UUID),
            Param("cursorCreatedAt", "query", _DATE_TIME),
        ),
        items_key="items",
        paging="keyset",
    ),
    Operation(
        "list_legora_legal_hold_users",
        "GET",
        "/legal-holds/{legalHoldId}/users",
        "legal-holds:read",
        "List the people a legal hold covers.",
        (Param("legalHoldId", "path", _UUID, required=True, arg="legal_hold_id"),),
    ),
    Operation(
        "list_legora_legal_hold_snapshots",
        "GET",
        "/legal-holds/{legalHoldId}/snapshots",
        "legal-holds:read",
        "List the snapshots of a legal hold.",
        (
            Param("legalHoldId", "path", _UUID, required=True, arg="legal_hold_id"),
            Param("sortDirection", "query", {"type": "string", "enum": ["asc", "desc"]}),
            Param("pageSize", "query", {"type": "integer", "minimum": 1, "maximum": 100}),
            Param("cursorId", "query", _UUID),
            Param("cursorCreatedAt", "query", _DATE_TIME),
        ),
        items_key="items",
        paging="keyset",
    ),
    Operation(
        "export_legora_legal_hold_snapshot",
        "POST",
        "/legal-holds/snapshots/{snapshotId}/exports",
        "legal-holds:read",
        "Start the zip export of a legal hold snapshot, wait up to 20 s and bring the zip into the conversation "
        "when ready (else answer the export_id for get_legora_snapshot_export).",
        (Param("snapshotId", "path", _UUID, required=True, arg="snapshot_id"),),
    ),
    Operation(
        "get_legora_snapshot_export",
        "GET",
        "/legal-holds/snapshots/{snapshotId}/exports/{exportId}",
        "legal-holds:read",
        "Check a snapshot export; once ready, its zip is brought into the conversation as a file.",
        (
            Param("snapshotId", "path", _UUID, required=True, arg="snapshot_id"),
            Param("exportId", "path", _UUID, required=True, arg="export_id"),
        ),
    ),
)


def covered_routes() -> set[tuple[str, str]]:
    """``(method, path)`` of every operation a tool reaches."""
    return {(op.method, op.path) for op in OPERATIONS}
