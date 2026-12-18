# Legora API coverage

The Legora provider (`backend/app/integrations/providers/legora`) offers one tool per operation of the Legora Public API, read from https://support.legora.com/api/index.md and every page under "API Docs" of https://support.legora.com/llms.txt on 18 Dec 2026. The tools are built from `operations.OPERATIONS` alone; `backend/tests/test_legora_provider.py` checks that every row below reaches a tool and that every tool has a row.

Base URL by region: EU `https://api.eu.legora.com/api/v1` (default), US `https://api.us.legora.com/api/v1`, AP `https://api.ap.legora.com/api/v1`, AU `https://api.au.legora.com/api/v1`. Auth: `Authorization: Bearer <organisation API key>`. Rate limit: 300 requests per 60 seconds.

## Public API (API key mode)

| Tool | Method | Path | Scope | Effect |
|---|---|---|---|---|
| `list_legora_matters` | GET | `/api/v1/matters` | `matters:read` | read |
| `get_legora_matter` | GET | `/api/v1/matters/{clientMatterId}` | `matters:read` | read |
| `list_legora_matters_metadata` | GET | `/api/v1/matters/metadata` | `matters:read` | read |
| `get_legora_matter_metadata` | GET | `/api/v1/matters/{clientMatterId}/metadata` | `matters:read` | read |
| `create_or_update_legora_matters` | POST | `/api/v1/matters` | `matters:write` | write |
| `delete_legora_matters` | DELETE | `/api/v1/matters` | `matters:write` | asks a person |
| `delete_legora_clients` | DELETE | `/api/v1/clients` | `matters:write` | asks a person |
| `list_legora_users` | GET | `/api/v1/users` | `users:read` | read |
| `get_legora_user` | GET | `/api/v1/users/{userId}` | `users:read` | read |
| `list_legora_groups` | GET | `/api/v1/groups` | `groups:read` | read |
| `list_legora_group_members` | GET | `/api/v1/groups/{id}/members` | `groups:read` | read |
| `list_legora_audit_logs` | GET | `/api/v1/audit-logs` | `audit-logs:read` | read |
| `list_legora_ai_action_activity` | GET | `/api/v1/ai-actions/activity` | `ai-actions:read` | read |
| `list_legora_ai_action_content` | GET | `/api/v1/ai-actions/content` | `ai-actions-content:read` | read |
| `get_legora_ai_action_content` | GET | `/api/v1/ai-actions/content/{actionId}` | `ai-actions-content:read` | read |
| `list_legora_projects` | GET | `/api/v1/projects` | `projects:read` | read |
| `sync_legora_legal_holds` | POST | `/api/v1/legal-holds/sync` | `legal-holds:write` | asks a person |
| `list_legora_legal_holds` | GET | `/api/v1/legal-holds` | `legal-holds:read` | read |
| `list_legora_legal_hold_users` | GET | `/api/v1/legal-holds/{legalHoldId}/users` | `legal-holds:read` | read |
| `list_legora_legal_hold_snapshots` | GET | `/api/v1/legal-holds/{legalHoldId}/snapshots` | `legal-holds:read` | read |
| `export_legora_legal_hold_snapshot` | POST | `/api/v1/legal-holds/snapshots/{snapshotId}/exports` | `legal-holds:read` | read (starts an export, brings the zip as a file) |
| `get_legora_snapshot_export` | GET | `/api/v1/legal-holds/snapshots/{snapshotId}/exports/{exportId}` | `legal-holds:read` | read (303 to the zip, brought as a file) |

## Ask Legora (OAuth mode)

| Tool | Server | Auth |
|---|---|---|
| `ask_legora` | `https://mcp.legora.com/mcp` (streamable HTTP MCP) | OAuth 2.1 per user: authorization server `https://token.legora.com` (from the server's protected resource metadata), scope `agent:invoke`, PKCE S256, dynamic client registration at `https://token.legora.com/mcp/oauth/register` |

The tool's arguments (task, optional project, one or two jurisdictions) are mapped onto the server's own input schema at call time, so a renamed argument on Legora's side does not break the call.

The old Swagger at `https://api.{region}.legora.com/api/v1/docs` closes on 1 Feb 2027 and is not used.
